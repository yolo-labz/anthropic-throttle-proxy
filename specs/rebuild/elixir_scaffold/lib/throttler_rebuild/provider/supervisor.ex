defmodule ThrottlerRebuild.Provider.Supervisor do
  @moduledoc """
  The subtree of ONE provider. Its children, in start order:

      config -> credentials -> metrics -> limiter -> upstream -> queue

  Strategy :one_for_all with a bounded restart intensity: a crash inside the
  lane rebuilds this lane's children only. The parent (Core.FleetSupervisor)
  is :one_for_one, so the siblings never see this restart.
  """
  use Supervisor
  alias ThrottlerRebuild.Provider

  def start_link(cfg),
    do: Supervisor.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :supervisor))

  @impl true
  def init(cfg) do
    children = [
      {Provider.Config, cfg},
      {Provider.CredentialStore, cfg},
      {Provider.Metrics, cfg},
      {Provider.Limiter, cfg},
      {Provider.Upstream, cfg},
      {Provider.Queue, cfg}
    ]

    Supervisor.init(children,
      strategy: :one_for_all,
      max_restarts: 5,
      max_seconds: 5
    )
  end
end
