defmodule ThrottlerRebuild.Core.FleetSupervisor do
  @moduledoc """
  Holds one `Provider.Supervisor` per lane with strategy :one_for_one.

  If a lane's own supervisor is lost, only that lane's subtree is rebuilt
  here; the sibling child specs are untouched.
  """
  use Supervisor

  def start_link(providers), do: Supervisor.start_link(__MODULE__, providers, name: __MODULE__)

  @impl true
  def init(providers) do
    children =
      Enum.map(providers, fn cfg ->
        Supervisor.child_spec({ThrottlerRebuild.Provider.Supervisor, cfg},
          id: {:provider, cfg.name}
        )
      end)

    Supervisor.init(children,
      strategy: :one_for_one,
      max_restarts: 3,
      max_seconds: 10
    )
  end
end
