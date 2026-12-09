defmodule ThrottlerRebuild.Provider.Limiter do
  @moduledoc """
  This lane's pushback state: its live ceiling and its TPM wall deadline.

  The idea mirrors `FairBearerLimiter` in the Python service
  (src/anthropic_throttle_proxy/limiter.py:795 at base c966774), but the state
  is per lane instead of one process-wide registry. Deliberately NOT modelled:
  the AIMD cooldown and success-based ramp of the Python class; here success
  only restores the ceiling one step while the lane is not walled.

  `record_pushback/2` is synchronous so that a lane which has just seen a 429
  is already walled before it releases its queue slot; a sibling lane is
  unaffected because this state lives in this lane's own process.
  """
  use GenServer
  alias ThrottlerRebuild.Provider

  def start_link(cfg),
    do: GenServer.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :limiter))

  def acquire(provider), do: GenServer.call(Provider.name(provider, :limiter), :acquire)

  def record_pushback(provider, retry_after_s),
    do: GenServer.call(Provider.name(provider, :limiter), {:pushback, retry_after_s})

  def record_success(provider), do: GenServer.call(Provider.name(provider, :limiter), :success)

  def walled?(provider), do: GenServer.call(Provider.name(provider, :limiter), :walled?)

  def ceiling(provider), do: GenServer.call(Provider.name(provider, :limiter), :ceiling)

  def reset(provider), do: GenServer.call(Provider.name(provider, :limiter), :reset)

  @impl true
  def init(cfg) do
    {:ok,
     %{
       provider: cfg.name,
       hard_max: cfg.max_concurrency,
       ceiling: cfg.max_concurrency,
       blocked_until: nil
     }}
  end

  @impl true
  def handle_call(:acquire, _from, state) do
    case wall(state) do
      :ok -> {:reply, :ok, state}
      {:rate_walled, _} = reason -> {:reply, {:error, reason}, state}
    end
  end

  def handle_call(:walled?, _from, state), do: {:reply, wall(state), state}

  def handle_call(:ceiling, _from, state), do: {:reply, state.ceiling, state}

  def handle_call({:pushback, retry_after_s}, _from, state) do
    until = now() + max(retry_after_s, 1) * 1_000
    {:reply, :ok, %{state | blocked_until: until, ceiling: max(1, state.ceiling - 1)}}
  end

  def handle_call(:success, _from, state) do
    ceiling =
      if state.blocked_until == nil,
        do: min(state.hard_max, state.ceiling + 1),
        else: state.ceiling

    {:reply, :ok, %{state | ceiling: ceiling}}
  end

  def handle_call(:reset, _from, state) do
    {:reply, :ok, %{state | ceiling: state.hard_max, blocked_until: nil}}
  end

  defp wall(%{blocked_until: nil}), do: :ok

  defp wall(%{blocked_until: until}) do
    left = until - now()
    if left <= 0, do: :ok, else: {:rate_walled, div(left + 999, 1_000)}
  end

  defp now, do: System.monotonic_time(:millisecond)
end
