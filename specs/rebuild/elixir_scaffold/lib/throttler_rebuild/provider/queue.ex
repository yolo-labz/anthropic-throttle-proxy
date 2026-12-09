defmodule ThrottlerRebuild.Provider.Queue do
  @moduledoc """
  This lane's concurrency gate and bounded wait list.

  `acquire/1` grants a slot or parks the CALLER (never the HTTP front) until a
  slot frees or `wait_ms` expires. A parked caller holds only its own
  connection process, which is what keeps one lane's backlog invisible to
  another lane.
  """
  use GenServer
  alias ThrottlerRebuild.Provider

  def start_link(cfg),
    do: GenServer.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :queue))

  def acquire(provider), do: GenServer.call(Provider.name(provider, :queue), :acquire, 30_000)

  def release(provider), do: GenServer.cast(Provider.name(provider, :queue), :release)

  def reset(provider), do: GenServer.call(Provider.name(provider, :queue), :reset)

  @impl true
  def init(cfg) do
    {:ok,
     %{
       provider: cfg.name,
       max: cfg.max_concurrency,
       wait_ms: cfg.wait_ms,
       inflight: 0,
       waiters: []
     }}
  end

  @impl true
  def handle_call(:acquire, from, state) do
    if state.inflight < state.max do
      {:reply, :ok, %{state | inflight: state.inflight + 1}}
    else
      ref = make_ref()
      timer = Process.send_after(self(), {:waiter_expired, ref}, state.wait_ms)
      waiter = %{from: from, ref: ref, timer: timer}
      {:noreply, %{state | waiters: state.waiters ++ [waiter]}}
    end
  end

  def handle_call(:reset, _from, state) do
    Enum.each(state.waiters, fn waiter ->
      Process.cancel_timer(waiter.timer)
      GenServer.reply(waiter.from, {:error, :reset})
    end)

    {:reply, :ok, %{state | inflight: 0, waiters: []}}
  end

  @impl true
  def handle_cast(:release, state) do
    state = %{state | inflight: max(state.inflight - 1, 0)}

    case state.waiters do
      [] ->
        {:noreply, state}

      [waiter | rest] ->
        Process.cancel_timer(waiter.timer)
        GenServer.reply(waiter.from, :ok)
        {:noreply, %{state | inflight: state.inflight + 1, waiters: rest}}
    end
  end

  @impl true
  def handle_info({:waiter_expired, ref}, state) do
    case Enum.split_with(state.waiters, &(&1.ref == ref)) do
      {[], waiters} ->
        {:noreply, %{state | waiters: waiters}}

      {[waiter], waiters} ->
        GenServer.reply(waiter.from, {:error, :queue_timeout})
        {:noreply, %{state | waiters: waiters}}
    end
  end
end
