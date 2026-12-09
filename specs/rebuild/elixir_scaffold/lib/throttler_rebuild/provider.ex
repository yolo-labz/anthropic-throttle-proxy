defmodule ThrottlerRebuild.Provider do
  @moduledoc """
  Naming for one provider subtree.

  Every process a lane starts is registered under a name derived from that
  lane's own name. A lane therefore has no handle for another lane's
  processes: nothing it holds can address them.
  """

  @roles [:supervisor, :config, :credentials, :metrics, :limiter, :upstream, :queue]

  def roles, do: @roles

  def name(provider, role) when role in @roles, do: :"#{provider}.#{role}"
end
