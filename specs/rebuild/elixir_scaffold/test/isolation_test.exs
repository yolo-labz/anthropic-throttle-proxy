defmodule ThrottlerRebuild.IsolationTest do
  use ExUnit.Case, async: false

  alias ThrottlerRebuild.Core.RoutingTable
  alias ThrottlerRebuild.Provider
  alias ThrottlerRebuild.Provider.{CredentialStore, Lane, Limiter, Metrics, Queue}

  setup do
    for provider <- [:walled, :healthy] do
      Limiter.reset(provider)
      Metrics.reset(provider)
      Queue.reset(provider)
    end

    :ok
  end

  test "a TPM 429 wall on :walled does not delay or fail :healthy" do
    walled =
      for i <- 1..3 do
        Task.async(fn -> Lane.request(:walled, %{body: "walled-#{i}"}) end)
      end

    Process.sleep(50)

    assert Enum.all?(walled, fn task -> Task.yield(task, 0) == nil end),
           "the walled lane should still be holding its upstream call"

    {micros, healthy} =
      :timer.tc(fn ->
        for _ <- 1..8, do: Lane.request(:healthy, %{body: "healthy"})
      end)

    assert Enum.all?(healthy, &match?({:ok, 200, _headers, _body}, &1)),
           "every healthy request must be 200 while the walled lane is busy"

    assert micros < 300_000,
           "8 healthy requests took #{div(micros, 1000)} ms while :walled was busy"

    walled_results = Enum.map(walled, &Task.await(&1, 6_000))

    assert Enum.all?(walled_results, fn
             {:ok, 429, headers, _body} -> List.keymember?(headers, "retry-after", 0)
             _ -> false
           end)

    assert Metrics.snapshot(:walled).counters.rate_limited >= 1
    assert Metrics.snapshot(:walled).counters.requests == 3
    assert Metrics.snapshot(:healthy).counters.rate_limited == 0
    assert Metrics.snapshot(:healthy).counters.ok == 8
  end

  test "a recorded wall fast-fails only its own lane" do
    Limiter.record_pushback(:walled, 60)

    assert {:ok, 429, headers, _body} = Lane.request(:walled, %{body: "x"})
    assert {"retry-after", _} = List.keyfind(headers, "retry-after", 0)

    assert {:ok, 200, _headers, _body} = Lane.request(:healthy, %{body: "y"})
    assert {:rate_walled, _} = Limiter.walled?(:walled)
    assert :ok = Limiter.walled?(:healthy)
  end

  test "each lane owns a distinct credential store" do
    assert CredentialStore.api_key(:walled) == "fake-walled-key"
    assert CredentialStore.api_key(:healthy) == "fake-healthy-key"
    assert CredentialStore.api_key(:walled) != CredentialStore.api_key(:healthy)
  end

  test "a crashed :walled child is restarted by its own supervisor, :healthy is untouched" do
    healthy_before = pids(:healthy)
    walled_upstream_before = Process.whereis(Provider.name(:walled, :upstream))

    assert {:ok, 200, _, _} = Lane.request(:healthy, %{body: "before"})

    Process.exit(walled_upstream_before, :kill)

    walled_upstream_after =
      wait_for_new_pid(Provider.name(:walled, :upstream), walled_upstream_before)

    walled_queue = wait_for_alive(Provider.name(:walled, :queue))

    assert is_pid(walled_upstream_after)
    assert walled_upstream_after != walled_upstream_before
    assert pids(:healthy) == healthy_before
    assert {:ok, 200, _, _} = Lane.request(:healthy, %{body: "after"})
    assert :sys.get_state(walled_queue).inflight == 0
  end

  test "losing the whole :walled subtree leaves :healthy serving" do
    healthy_before = pids(:healthy)
    walled_supervisor_before = Process.whereis(Provider.name(:walled, :supervisor))

    Process.exit(walled_supervisor_before, :kill)

    walled_supervisor_after =
      wait_for_new_pid(Provider.name(:walled, :supervisor), walled_supervisor_before)

    _ = wait_for_alive(Provider.name(:walled, :queue))

    assert walled_supervisor_after != walled_supervisor_before
    assert pids(:healthy) == healthy_before
    assert {:ok, 200, _, _} = Lane.request(:healthy, %{body: "still healthy"})
  end

  test "no lane process holds a sibling lane's name in its state" do
    for provider <- [:walled, :healthy],
        other <- [:walled, :healthy],
        provider != other,
        role <- Provider.roles() -- [:supervisor] do
      name = Provider.name(provider, role)
      state = name |> Process.whereis() |> :sys.get_state()

      refute contains_atom?(state, other), "#{name} state mentions #{inspect(other)}"
    end
  end

  test "the routing table is the core's only provider address book" do
    assert Enum.sort(RoutingTable.names()) == [:healthy, :walled]
    assert {:ok, %{name: :walled, queue: :"walled.queue"}} = RoutingTable.resolve(:walled)
  end

  defp pids(provider) do
    for role <- [:metrics, :queue, :upstream, :limiter, :config, :credentials], into: %{} do
      {role, Process.whereis(Provider.name(provider, role))}
    end
  end

  defp wait_for_new_pid(name, old_pid, tries \\ 300) do
    case Process.whereis(name) do
      pid when is_pid(pid) and pid != old_pid ->
        pid

      _ when tries > 0 ->
        Process.sleep(10)
        wait_for_new_pid(name, old_pid, tries - 1)

      other ->
        other
    end
  end

  defp wait_for_alive(name, tries \\ 300) do
    case Process.whereis(name) do
      pid when is_pid(pid) ->
        pid

      _ when tries > 0 ->
        Process.sleep(10)
        wait_for_alive(name, tries - 1)

      other ->
        other
    end
  end

  defp contains_atom?(term, atom) when is_atom(term), do: term == atom

  defp contains_atom?(term, atom) when is_map(term),
    do: Enum.any?(term, fn {k, v} -> contains_atom?(k, atom) or contains_atom?(v, atom) end)

  defp contains_atom?(term, atom) when is_list(term),
    do: Enum.any?(term, &contains_atom?(&1, atom))

  defp contains_atom?(term, atom) when is_tuple(term),
    do: contains_atom?(Tuple.to_list(term), atom)

  defp contains_atom?(_term, _atom), do: false
end
