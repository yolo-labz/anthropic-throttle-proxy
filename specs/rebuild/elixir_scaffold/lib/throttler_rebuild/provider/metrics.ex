defmodule ThrottlerRebuild.Provider.Metrics do
  @moduledoc """
  This lane's counters, in its own process. The core's /health only reads
  this snapshot; it never reads the lane's queue or limiter.

  `record/2` is synchronous on purpose: a caller that returns from
  `Lane.request/2` has already updated its own counters, which makes the
  isolation test deterministic without sleeping.
  """
  use GenServer
  alias ThrottlerRebuild.Provider

  @events [
    :requests,
    :ok,
    :rate_limited,
    :lane_wall_drained,
    :queue_waited,
    :queue_timeout,
    :upstream_error
  ]

  def start_link(cfg),
    do: GenServer.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :metrics))

  def record(provider, event) when event in @events,
    do: GenServer.call(Provider.name(provider, :metrics), {:record, event})

  def snapshot(provider), do: GenServer.call(Provider.name(provider, :metrics), :snapshot)

  def reset(provider), do: GenServer.call(Provider.name(provider, :metrics), :reset)

  @impl true
  def init(cfg) do
    {:ok, %{provider: cfg.name, started_at: now(), counters: fresh_counters()}}
  end

  @impl true
  def handle_call({:record, event}, _from, state) do
    {:reply, :ok, %{state | counters: Map.update!(state.counters, event, &(&1 + 1))}}
  end

  def handle_call(:snapshot, _from, state) do
    {:reply,
     %{provider: state.provider, uptime_ms: now() - state.started_at, counters: state.counters},
     state}
  end

  def handle_call(:reset, _from, state) do
    {:reply, :ok, %{state | counters: fresh_counters(), started_at: now()}}
  end

  defp fresh_counters, do: Map.new(@events, &{&1, 0})

  defp now, do: System.monotonic_time(:millisecond)
end
