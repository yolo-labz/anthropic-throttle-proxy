defmodule ThrottlerRebuild.Provider.Lane do
  @moduledoc """
  The only path into a lane: metrics -> limiter -> queue -> upstream.

  Every call is addressed through `Provider.name/2` for THIS lane, so the
  function cannot observe a sibling even by mistake. A lane that is walled
  answers from its own limiter and never reaches the upstream; a lane whose
  queue is full parks its own caller only.

  All writes to metrics and to the limiter are synchronous, so the state a
  caller returns with is already visible to the next caller of the same lane.
  """
  alias ThrottlerRebuild.Provider.{Fake, Limiter, Metrics, Queue, Upstream}

  def request(provider, request) do
    with :ok <- guarded(fn -> Metrics.record(provider, :requests) end),
         :ok <- guarded(fn -> Limiter.acquire(provider) end),
         :ok <- acquire_queue(provider) do
      try do
        case guarded(fn -> Limiter.walled?(provider) end) do
          :ok ->
            hit_upstream(provider, request)

          {:rate_walled, retry_after_s} ->
            Metrics.record(provider, :lane_wall_drained)
            {:ok, 429, Fake.tpm_headers(retry_after_s), Fake.tpm_body()}

          {:error, :lane_restarting} = error ->
            error
        end
      after
        safe_release(provider)
      end
    else
      {:error, {:rate_walled, retry_after_s}} ->
        {:ok, 429, Fake.tpm_headers(retry_after_s), Fake.tpm_body()}

      {:error, :queue_timeout} ->
        Metrics.record(provider, :queue_timeout)

        {:ok, 503, [{"retry-after", "1"}, {"content-type", "text/plain"}],
         "lane queue wait exceeded"}

      {:error, :lane_restarting} = error ->
        error
    end
  end

  defp hit_upstream(provider, request) do
    case guarded(fn -> Upstream.call(provider, request) end) do
      {status, headers, body} ->
        if status == 429 do
          Metrics.record(provider, :rate_limited)
          Limiter.record_pushback(provider, retry_after(headers))
        else
          Metrics.record(provider, :ok)
          Limiter.record_success(provider)
        end

        {:ok, status, headers, body}

      other ->
        other
    end
  end

  defp acquire_queue(provider) do
    started = System.monotonic_time(:millisecond)

    case guarded(fn -> Queue.acquire(provider) end) do
      :ok ->
        if System.monotonic_time(:millisecond) - started > 100 do
          Metrics.record(provider, :queue_waited)
        end

        :ok

      other ->
        other
    end
  end

  defp guarded(fun) do
    fun.()
  catch
    :exit, _reason -> {:error, :lane_restarting}
  end

  defp safe_release(provider) do
    Queue.release(provider)
  catch
    :exit, _reason -> :ok
  end

  defp retry_after(headers) do
    case List.keyfind(headers, "retry-after", 0) do
      {"retry-after", value} ->
        case Integer.parse(value) do
          {seconds, _} when seconds > 0 -> seconds
          _ -> default_retry_after()
        end

      nil ->
        default_retry_after()
    end
  end

  defp default_retry_after, do: 5
end
