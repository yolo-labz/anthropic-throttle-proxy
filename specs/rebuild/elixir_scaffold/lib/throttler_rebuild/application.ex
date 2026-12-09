defmodule ThrottlerRebuild.Application do
  @moduledoc """
  One supervision tree: core (front + routing table) plus one child subtree
  per provider. The top-level strategy is :one_for_one, so a core restart or
  a provider restart never cascades into a sibling.
  """
  use Application

  @impl true
  def start(_type, _args) do
    providers = ThrottlerRebuild.Fleet.providers()

    children = [
      {ThrottlerRebuild.Core.RoutingTable, providers},
      {ThrottlerRebuild.Core.FleetSupervisor, providers},
      {ThrottlerRebuild.Core.HttpFront, [port: Application.get_env(:throttler_rebuild, :port, 0)]}
    ]

    Supervisor.start_link(children, strategy: :one_for_one, name: ThrottlerRebuild.Supervisor)
  end
end
