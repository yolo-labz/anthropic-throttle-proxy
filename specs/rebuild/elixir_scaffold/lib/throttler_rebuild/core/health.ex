defmodule ThrottlerRebuild.Core.Health do
  @moduledoc """
  Read-only aggregation. This module holds no state and no process.

  It reads the routing table (core-owned) and, for each lane, calls that
  lane's OWN metrics process. It never reads a queue, limiter, credential
  store or config of a lane, and it cannot write anywhere.
  """

  def snapshot do
    entries = ThrottlerRebuild.Core.RoutingTable.entries()

    %{
      generated_at: DateTime.utc_now() |> DateTime.to_iso8601(),
      isolation: %{
        core_owns: [
          "http front",
          "routing table",
          "read-only health/metrics aggregation"
        ],
        provider_owns: [
          "queue",
          "limiter",
          "credential store",
          "metrics",
          "config"
        ]
      },
      providers:
        Enum.map(entries, fn {name, _entry} ->
          %{
            name: name,
            health: "reported by its own metrics process",
            metrics: ThrottlerRebuild.Provider.Metrics.snapshot(name)
          }
        end)
    }
  end
end
