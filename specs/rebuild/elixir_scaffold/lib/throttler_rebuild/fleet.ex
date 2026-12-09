defmodule ThrottlerRebuild.Fleet do
  @moduledoc """
  Static fleet definition for the scaffold: one map per provider lane.

  Everything a lane needs is inside its own map. No lane entry references
  another lane. `max_concurrency`, `wait_ms` and `response_delay_ms` are
  scaffold knobs so the isolation test can hold one lane busy while it
  measures the other; they are not vendor configuration.
  """

  def providers do
    [
      %{
        name: :walled,
        mode: :rate_limited,
        max_concurrency: 1,
        wait_ms: 5_000,
        response_delay_ms: 1_500,
        retry_after_s: 60,
        api_key: "fake-walled-key",
        credential_lease: "lease-walled"
      },
      %{
        name: :healthy,
        mode: :healthy,
        max_concurrency: 4,
        wait_ms: 1_000,
        response_delay_ms: 0,
        retry_after_s: 60,
        api_key: "fake-healthy-key",
        credential_lease: "lease-healthy"
      }
    ]
  end
end
