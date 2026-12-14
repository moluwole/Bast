# AI

Import the calls from `bast.ai` (the `ai` feature). The errors are in `bast.errors`, the driver types in
`bast.ai.driver`, and the test helpers in `bast.testing.ai`. The feature is described, with examples, in
[AI](../features/ai.md).

## The calls

::: bast.ai.calling.generate

::: bast.ai.calling.extract

::: bast.ai.calling.embed

::: bast.ai.usage

::: bast.ai.runtime

::: bast.ai.usage_store.UsageSummary

::: bast.ai.state.AiRuntime

## Configuration

What `config/ai.py` becomes. These classes are read-only: you write the dicts, not these.

::: bast.ai.config.Provider

::: bast.ai.config.NamedModel

::: bast.ai.config.Price

::: bast.ai.config.AiConfig

Defaults, in `bast.ai.config`: `DEFAULT_TIMEOUT` = `60` seconds per attempt, `DEFAULT_DEADLINE` = `180` seconds
per call, `DEFAULT_RETRIES` = `2`, `DEFAULT_MAX_OUTPUT` = `16000` tokens.

## Usage stores

Which one is used follows the features that are on ([Where usage is kept](../features/ai.md#where-usage-is-kept)).

::: bast.ai.usage_store.UsageStore

::: bast.ai.usage_store.UsageRow

::: bast.ai.usage_store.DatabaseUsage

::: bast.ai.usage_store.RedisUsage

::: bast.ai.usage_store.LogUsage

Constants, in `bast.ai.usage_store`: `MICROS` = `6` (money is kept as integer millionths: `to_micros` and
`from_micros` convert), `REDIS_PREFIX` = `"bast:ai:total:"`, `REDIS_TTL` = 40 days, `OUTAGE_RETRY_AFTER` = `1`
second, `OUTAGE_LOG_EVERY` = `60` seconds between two outage warnings, `NO_ORGANIZATION` = `0` (the
`bast_ai_totals` key of the calls made with no organization) and `TOTAL_ATTEMPTS` = `50` (the transactions one
usage write may try when its increment of the month's total conflicts with another's) and `WRITTEN_TOTAL_TTL` =
`60` seconds (how long a database store remembers the last total it wrote, which a check counts at least).

::: bast.ai.usage_store.reconcile_totals

## The tables and the action

With `database` on, `bast_ai_usage` (`AiUsage`) holds one row per attempt (the history), `bast_ai_totals`
(`AiTotal`) one running total per organization and month, and `bast_ai_limits` (`AiLimit`) one limit per
organization, all in integer millionths. None is served on any door.

::: bast.ai.models.AiTotal

::: bast.ai.actions.SetAiLimit

The policy it checks is `ai_limits.set`, denied to everyone until your app registers it. `MAX_LIMIT` in
`bast.ai.actions` is `9000000000000`.

## Drivers

::: bast.ai.driver.Driver

::: bast.ai.driver.Capabilities

::: bast.ai.driver.ModelRequest

::: bast.ai.driver.ModelReply

::: bast.ai.driver.Message

::: bast.ai.driver.Usage

::: bast.ai.driver.Embeddings

::: bast.ai.driver.DriverStream

The errors a driver raises, never the provider's own:

::: bast.ai.driver.DriverError

::: bast.ai.driver.TemporaryError

::: bast.ai.driver.RateLimitedError

::: bast.ai.driver.RefusedError

::: bast.ai.driver.RequestRejected

Entry-point group for drivers from packages: `bast.ai.drivers`. The built-in names `anthropic` and `openai` are
reserved and not shipped yet.

## The errors

::: bast.errors.AiLimitReached

::: bast.errors.AiUnavailable

::: bast.errors.AiRefused

::: bast.errors.AiInvalidAnswer

## Testing

::: bast.testing.ai.fake_ai

::: bast.testing.ai.DriverSuite

::: bast.ai.drivers.fake.FakeDriver

## Related

- [AI](../features/ai.md)
- [AI safety](../ai-safety.md)
- [Errors](errors.md)
