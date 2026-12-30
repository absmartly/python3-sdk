# ABsmartly Python SDK

A/B Smartly - Python SDK

## Compatibility

The ABsmartly Python SDK is compatible with Python 3.
It provides both a blocking and an asynchronous interface.

## Installation

Install the SDK using pip:

```bash
pip install absmartly
```

### Dependencies

```text
setuptools~=60.2.0
requests~=2.28.1
urllib3~=1.26.12
jsons~=1.6.3
```

#### Optional: Brotli context responses

To let the context fetch advertise and decode `br` responses, install the
`brotli` extra (available from 0.5.1; this command resolves once 0.5.1 is
published on PyPI):

```bash
pip install --upgrade "absmartly[brotli]>=0.5.1"
```

The extra installs a patched codec: `brotli >= 1.2.1` on CPython and Intel
macOS PyPy, `brotlicffi >= 1.2.1.0` elsewhere. `requests`/`urllib3` then add
`br` to `Accept-Encoding` through their normal decoder selection. Without an
importable codec, the SDK negotiates gzip as before.

If you installed `brotlicffi` yourself, upgrade it to `brotlicffi >= 1.2.1.0`:
urllib3 can prefer it over `brotli`, so installing patched `brotli` alone does
not ensure urllib3 uses it.

## Getting Started

Please follow the [installation](#installation) instructions before trying the following code.

### Initialization

This example assumes an API Key, an Application, and an Environment have been created in the ABsmartly web console.

#### Recommended: Named Parameters

```python
from sdk import ABsmartly, ContextConfig

def main():
    sdk = ABsmartly.create(
        endpoint="https://your-company.absmartly.io/v1",
        api_key="YOUR-API-KEY",
        application="website",
        environment="production"
    )

    context_config = ContextConfig()
    context_config.units = {"session_id": "5ebf06d8cb5d8137290c4abb64155584fbdb64d8"}
    ctx = sdk.create_context(context_config)
    ctx.wait_until_ready()
```

#### With Optional Parameters

```python
from sdk import ABsmartly, ContextConfig

sdk = ABsmartly.create(
    endpoint="https://your-company.absmartly.io/v1",
    api_key="YOUR-API-KEY",
    application="website",
    environment="production",
    timeout=5,      # Connection timeout in seconds (default: 3)
    retries=3       # Max retries on failure (default: 5)
)
```

#### Alternative: Manual Configuration

For use cases where you need to manually configure all components:

```python
from sdk import (
    ABsmartly,
    ABsmartlyConfig,
    Client,
    ClientConfig,
    ContextConfig,
    DefaultHTTPClient,
    DefaultHTTPClientConfig,
)

def main():
    client_config = ClientConfig()
    client_config.endpoint = "https://your-company.absmartly.io/v1"
    client_config.api_key = "YOUR-API-KEY"
    client_config.application = "website"
    client_config.environment = "production"

    default_client_config = DefaultHTTPClientConfig()
    default_client_config.max_retries = 5
    default_client_config.connection_timeout = 3
    default_client = DefaultHTTPClient(default_client_config)

    sdk_config = ABsmartlyConfig()
    sdk_config.client = Client(client_config, default_client)
    sdk = ABsmartly(sdk_config)

    context_config = ContextConfig()
    context_config.units = {"session_id": "5ebf06d8cb5d8137290c4abb64155584fbdb64d8"}
    ctx = sdk.create_context(context_config)
    ctx.wait_until_ready()
```

**SDK Options**

| Config                 | Type                                          | Required? | Default     | Description                                                                                                                                                                   |
| :--------------------- | :-------------------------------------------- | :-------: | :---------: | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| endpoint               | `str`                                         |  &#9989;  | `None`      | The URL to your API endpoint. Most commonly `"https://your-company.absmartly.io/v1"`                                                                                         |
| api_key                | `str`                                         |  &#9989;  | `None`      | Your API key which can be found on the Web Console.                                                                                                                           |
| environment            | `str`                                         |  &#9989;  | `None`      | The environment of the platform where the SDK is installed. Environments are created on the Web Console and should match the available environments in your infrastructure.   |
| application            | `str`                                         |  &#9989;  | `None`      | The name of the application where the SDK is installed. Applications are created on the Web Console and should match the applications where your experiments will be running. |
| timeout                | `int`                                         | &#10060;  | `3`         | Connection timeout in seconds before the SDK will stop trying to connect.                                                                                                     |
| retries                | `int`                                         | &#10060;  | `5`         | The number of retries before the SDK stops trying to connect.                                                                                                                 |
| event_logger           | `ContextEventLogger`                          | &#10060;  | `None`      | A callback handler which runs after SDK events.                                                                                                                               |
| context_data_provider  | `ContextDataProvider`                         | &#10060;  | auto        | Custom provider for context data (advanced usage, manual configuration only)                                                                                                  |
| context_event_handler  | `ContextEventHandler`                         | &#10060;  | auto        | Custom handler for publishing events (advanced usage, manual configuration only)                                                                                              |

## Creating a New Context

### Synchronously

```python
context_config = ContextConfig()
context_config.units = {"session_id": "5ebf06d8cb5d8137290c4abb64155584fbdb64d8"}
context_config.publish_delay = 10
context_config.refresh_interval = 5

ctx = sdk.create_context(context_config)
ctx.wait_until_ready()

if ctx:
    print("Context ready")
```

### Asynchronously

```python
context_config = ContextConfig()
context_config.units = {"session_id": "5ebf06d8cb5d8137290c4abb64155584fbdb64d8"}
context_config.publish_delay = 10
context_config.refresh_interval = 5

ctx = sdk.create_context(context_config)
ctx.wait_until_ready_async()
```

### With Pre-fetched Data

When doing full-stack experimentation with ABsmartly, we recommend creating a context only once on the server-side.
Creating a context involves a round-trip to the ABsmartly event collector.
We can avoid repeating the round-trip on the client-side by reusing the server-side context data.

```python
context_config = ContextConfig()
context_config.units = {
    "session_id": "5ebf06d8cb5d8137290c4abb64155584fbdb64d8",
    "user_id": "12345"
}

ctx = sdk.create_context(context_config)
ctx.wait_until_ready()

context_data = ctx.get_data()

another_config = ContextConfig()
another_config.units = {"session_id": "another-user-session-id"}

another_ctx = sdk.create_context_with(another_config, context_data)
```

### Refreshing the Context with Fresh Experiment Data

For long-running contexts, the context is usually created once when the application is first started.
However, any experiments being tracked in your production code, but started after the context was created, will not be triggered.
To mitigate this, we can use the `refresh_interval` parameter on the context config.

```python
context_config = ContextConfig()
context_config.units = {"session_id": "5ebf06d8cb5d8137290c4abb64155584fbdb64d8"}
context_config.refresh_interval = 5  # Refresh every 5 seconds

ctx = sdk.create_context(context_config)
```

Alternatively, the `refresh()` method can be called manually.
The `refresh()` method pulls updated experiment data from the ABsmartly collector and will trigger recently started experiments when `get_treatment()` is called again.

```python
context.refresh()
```

### Setting Extra Units

You can add additional units to a context by calling the `set_unit()` or the `set_units()` method.
This method may be used for example, when a user logs in to your application, and you want to use the new unit type to the context.

Please note that **you cannot override an already set unit type** as that would be a change of identity, and will throw an exception. In this case, you must create a new context instead.

The `set_unit()` and `set_units()` methods can be called before the context is ready.

```python
context.set_unit("db_user_id", "1000013")

context.set_units({
    "db_user_id": "1000013"
})
```

## Basic Usage

### Selecting a Treatment

```python
treatment = context.get_treatment("exp_test_experiment")

if treatment == 0:
    # User is in control group (variant 0)
    pass
else:
    # User is in treatment group
    pass
```

### Treatment Variables

```python
button_color = context.get_variable_value("button.color", "red")
```

#### Shared Variable Keys

When several experiments define the same variable key (in any of their variants), `get_variable_value` and `peek_variable_value` check them in experiment id order and use the first one the unit is in: assigned (including a unit outside traffic, which gets control), overridden with `set_override`, or chosen by an assignment rule. That experiment wins the key:

- The value comes from the winner's variant. If that variant does not define the key, the default you passed is returned; later experiments are not consulted, so which arm the unit got never changes which experiment is used.
- Only the winner is exposed. Experiments that were checked and lost (for example a strict audience mismatch, or a unit type that is not set for an experiment that needs it for traffic assignment) get no exposure. A full-on experiment does not need its unit, so it can win and be exposed with the unit unset.
- This also applies when only one experiment defines the key: if the unit is not in it (a strict audience mismatch, or a unit type that is not set for an experiment that is not full-on), nothing wins, the default is returned and no experiment exposure is published. A non-suppressing holdout can still publish its exposure when the candidate’s unit is set. `get_treatment` still exposes that experiment.
- If no experiment wins, a held-out experiment defining the key supplies its control value (see [Holdouts](#holdouts)); otherwise the default is returned and no experiment exposure is published (the checked experiments' holdouts can still publish theirs).
- `peek_variable_value` resolves the same winner and exposes nothing.

#### Listing Variable Keys

`get_variable_keys()` maps each variable key to the name of one experiment that defines it, keeping the v0.2.4 shape. When several experiments define the same key, it returns the lowest-id experiment (the first one variable lookups visit). Use `get_variable_keys_all()` to get every experiment defining each key, in experiment id order, matching the JavaScript SDK's `variableKeys()`.

```python
keys = context.get_variable_keys()
# {"button.color": "exp_test_abc", "banner.size": "exp_test_ab"}

all_keys = context.get_variable_keys_all()
# {"button.color": ["exp_test_abc"], "banner.size": ["exp_test_ab", "exp_test_banner"]}
```

> **Note:** v0.2.4 returned one experiment name per key, the last one in the payload. Since 0.3.0 `get_variable_keys()` returns the lowest-id experiment instead, and `get_variable_keys_all()` returns every experiment.

### Peek at Treatment Variants

Although generally not recommended, it is sometimes necessary to peek at a treatment or variable without triggering an exposure.
The ABsmartly SDK provides a `peek_treatment()` method for that.

```python
treatment = context.peek_treatment("exp_test_experiment")

if treatment == 0:
    # User is in control group (variant 0)
    pass
else:
    # User is in treatment group
    pass
```

#### Peeking at Variables

```python
variable = context.peek_variable_value("my_variable", None)
```

### Overriding Treatment Variants

During development, for example, it is useful to force a treatment for an experiment. This can be achieved with the `set_override()` and/or `set_overrides()` methods.

The `set_override()` and `set_overrides()` methods can be called before the context is ready.

```python
context.set_override("exp_test_experiment", 1)

context.set_overrides({
    "exp_test_experiment": 1,
    "exp_another_experiment": 0
})
```

### Holdouts

A holdout keeps a share of your units out of a group of experiments, so you can measure their combined effect. Holdouts are configured in the ABsmartly web console; the SDK applies them automatically, with no code changes.

The context data lists the holdouts, and each experiment lists the holdouts covering it in `holdoutIds`. For each covering holdout, the unit is placed in one of the holdout's arms (its unit is the covered experiment's unit) and stays there for the life of the context, unless the holdout's iteration changes.

- Arm 0 holds the unit out of every covered experiment.
- In a holdout with three arms, arm 1 holds the unit out of covered experiments that are not full-on; full-on experiments are assigned normally.
- Any other arm leaves the experiment to its normal assignment.

A unit held out by any of the experiment's holdouts gets the control variant (0). For a variable key, the held-out experiment's control value is returned only when no assigned or overridden experiment defining the same key wins it:

```python
treatment = context.get_treatment("exp_covered_by_holdout")  # 0 when held out
color = context.get_variable_value("button.color", "red")  # control value when held out
```

Unless an override or a matching assignment rule chose its variant, the held-out experiment publishes no exposure of its own. The first read of a covered experiment (`get_treatment`, `get_variable_value`) instead publishes each holdout's exposure, named after the holdout, with the unit's arm as its variant. Each holdout is published once per unit type and holdout iteration, however many covered experiments are read; a new iteration publishes again. A variable read checks every experiment defining the key up to the winner (see [Shared Variable Keys](#shared-variable-keys)), and each one it checks publishes its holdouts' exposures, even when it does not win; its own exposure is published only if it wins. A holdout needs the covered experiment's unit: while that unit is not set, the holdout neither holds the unit out nor publishes. `peek_treatment` and `peek_variable_value` publish nothing.

An override (`set_override`) or a matching assignment rule still decides the variant of a held-out unit, and the holdout exposures are still published. Custom assignments, audiences, full-on variants and traffic do not apply to a held-out unit.

### Switchback Experiments

A switchback experiment randomizes clusters over time: for each period on a fixed time grid, the SDK draws one variant per cluster (for example per store or city), which every unit in that cluster gets unless a higher-priority decision applies (an override, an assignment rule, a strict audience, full-on, traffic or a custom assignment). A cluster can draw the same variant in consecutive periods. Switchbacks are configured in the ABsmartly web console, and the SDK serves them automatically. Your code calls `get_treatment`, `get_variable_value` and their `peek_` variants as usual. The SDK follows the rules of the Java SDK ([`SWITCHBACK.md`](https://github.com/absmartly/java-sdk/blob/main/SWITCHBACK.md)) and the ABsmartly Collector.

The cluster comes from your context's units and attributes. The experiment links one or more unit types to an attribute path, in a fixed order. The first unit (in that order) whose attribute has a value is the serving unit, and the value is the cluster key:

```python
context.set_unit("store_id", "store-42")
context.set_attribute("store", {"city": "Lisbon"})  # path "store/city"

treatment = context.get_treatment("exp_switchback")  # Lisbon's variant in this period
```

- Only a non-empty string or a whole-number `int` gives a cluster key (an `int` is keyed as its decimal text, so `42` and `"42"` are the same cluster). Floats (including `3.0`), booleans, `None`, `""`, dicts and lists give no value. Paths separate keys with `/` (`store/city`, `items/0/city`); a quoted segment (`'a/b'`) is a literal key.
- Without an explicit override (`set_override`, which always serves and is exposed): no value, or two linked units with different values, or a value outside the experiment's allowed cluster values gives the unit the control variant (0) and publishes no exposure. An allowed value given as a JSON integer matches its decimal text, as in Java (`[17]` admits `"17"` and `17`). The SDK never falls back to assigning the unit itself.
- No unit of a linked type and no override: the experiment does not apply (control, nothing published).
- Before the schedule starts, or with a schedule the SDK cannot serve, the unit gets the control variant and nothing is published. Overrides, assignment rules, strict audiences and full-on variants still apply.
- The cluster is read once per period: a `set_attribute` later in the same period does not move the unit to another cluster. The next period reads it again.
- An exposing read (`get_treatment`, or a variable read the switchback wins) publishes at most one exposure per period slot, stamped with the time that chose the period; a peek and a silent control publish none. A change that replaces the slot within the period (for example a refresh that makes the experiment full-on) is exposed again, as for a unit experiment. The exposure looks the same as a unit experiment's, under the serving unit's type. Attributes are still published with their timestamps, because the Collector re-resolves the cluster from them. Do not change the cluster key after the cluster is first read in a period (including by a peek) and before exposure in that period. This sequence is unsupported; the SDK may keep the timestamp of the earlier cluster read.
- If an integration calls `queue_exposure` directly on a switchback assignment, the exposure time (`exposedAt`, or the context clock if unset) must belong to that assignment’s period, the experiment must still have the same schedule (a refresh to a new iteration, grid or cluster map invalidates older assignments), and the attributes set by then must resolve the same cluster (and serving unit) the assignment was served under. A timestamp that does not, or a non-finite one, is rejected without marking the assignment exposed.
- A `get_assignment` override may return the SDK's switchback assignment, a `copy.copy` of it, or a wrapper. The period and exposure time are those of the override's own lookup of that assignment: a `copy.copy` keeps the lookup it was copied after, while the assignment itself and any other wrapper follow the override's latest lookup of the same slot (except in a read that installs the context's first switchback; see the next point).
- The timing guarantee is one clock reading per resolution: the variant served and the exposure published (its `exposedAt`) come from the same reading, so they always fall in the same period, and a time the override discarded is never published. Separate lookups an override makes before it returns each read the clock; they are not tied to one reading. If an earlier lookup the override then discarded (its own, or one in a nested read such as a peek) was the first to read the period's cluster, and the attributes give another cluster at the returned lookup's time, the returned assignment is resolved again for that cluster: the served arm, the cluster and the exposure time all come from the returned lookup, and the discarded lookup's time is never published. A variant or variables the override changed on a copy or wrapper it returns are kept as it set them. This does not change the rule above that the assignment itself and a wrapper follow the override's latest lookup of the same slot: a later lookup of that slot is not a discarded one. This matters only when an override installs the context's first switchback during a read (for example by calling `refresh` in `get_assignment`) and then looks a switchback up again before returning: that read has no timing scope, so the later lookup can serve and publish the next period, a `copy.copy` follows the later lookup of the same slot instead of keeping its own, and a variable read can take the reading of a nested read the override made. The Java and JavaScript SDKs behave the same way: they read the clock once per resolution and expose no overridable assignment hook.
- Holdouts never apply to a switchback experiment.
- A switchback is a shared-variable-key candidate like any experiment (see [Shared Variable Keys](#shared-variable-keys)): a variable read exposes only the experiment that wins the key, as in the Java SDK, so a switchback that loses the key records no exposure.

## Advanced

### Context Attributes

Attributes are used to pass meta-data about the user and/or the request.
They can be used later in the Web Console to create segments or audiences.

The `set_attribute()` and `set_attributes()` methods can be called before the context is ready.

```python
context.set_attribute("user_agent", request.headers.get("User-Agent"))

context.set_attributes({
    "customer_age": "new_customer",
    "account_type": "premium"
})
```

Audience filters can also use `application` and `environment`, the application and environment names configured in the SDK. They are always available for audience evaluation, but they are not real attributes: they are never added to published attributes (the collector adds them server-side), not even with `include_system_attributes=True`, which only publishes `sdk_name` and `sdk_version`, and `get_attributes()` does not return them. Names that are not configured or empty are left out. An attribute you set with the same name, at any time, takes precedence:

```python
context.set_attribute("environment", "staging")  # audiences now see "staging"
```

The SDK no longer exposes an automatic `app_version` to audiences. An `app_version` you set yourself with `set_attribute("app_version", ...)` is still evaluated and published like any other attribute.

### Custom Assignments

Sometimes it may be necessary to override the automatic selection of a variant. For example, if you wish to have your variant chosen based on data from an API call. This can be accomplished using the `set_custom_assignment()` method.

```python
context.set_custom_assignment("exp_test_not_eligible", 3)
```

If you are running multiple experiments and need to choose different custom assignments for each one, you can do so using the `set_custom_assignments()` method.

```python
context.set_custom_assignments({
    "exp_test_experiment": 1,
    "exp_another_experiment": 2
})
```

### Tracking Goals

Goals are created in the ABsmartly web console.

```python
context.track("payment", {
    "item_count": 1,
    "total_amount": 1999.99
})
```

### Publishing Pending Data

Sometimes it is necessary to ensure all events have been published to the ABsmartly collector, before proceeding.
You can explicitly call the `publish()` or `publish_async()` methods.

```python
context.publish()

context.publish_async()
```

### Finalizing

The `close()` and `close_async()` methods will ensure all events have been published to the ABsmartly collector, like `publish()`, and will also "seal" the context, throwing an error if any method that could generate an event is called. Overrides and custom assignments, including the bulk setters, remain allowed after finalization; treatment and variable reads still raise the finalized error.

```python
context.close()

context.close_async()
```

### Custom Event Logger

The ABsmartly SDK can be instantiated with an event logger used for all contexts.
In addition, an event logger can be specified when creating a particular context, in the `ContextConfig`.

```python
from sdk import ABsmartly, ContextEventLogger, EventType


class CustomEventLogger(ContextEventLogger):
    def handle_event(self, event_type: EventType, data):
        if event_type == EventType.ERROR:
            print(f"Error: {data}")
        elif event_type == EventType.READY:
            print("Context is ready")
        elif event_type == EventType.EXPOSURE:
            print(f"Exposed to experiment: {data.name}")
        elif event_type == EventType.GOAL:
            print(f"Goal tracked: {data.name}")
        elif event_type == EventType.REFRESH:
            print("Context refreshed")
        elif event_type == EventType.PUBLISH:
            print("Events published")
        elif event_type == EventType.CLOSE:
            print("Context closed")


sdk = ABsmartly.create(
    endpoint="https://your-company.absmartly.io/v1",
    api_key="YOUR-API-KEY",
    application="website",
    environment="production",
    event_logger=CustomEventLogger()
)

# Or with advanced configuration
sdk_config.context_event_logger = CustomEventLogger()
```

The data parameter depends on the type of event.

**Event Types**

| Event      | When                                                       | Data                                        |
| :--------- | :--------------------------------------------------------- | :------------------------------------------ |
| `Error`    | `Context` receives an error                                | Exception object                            |
| `Ready`    | `Context` turns ready                                      | `ContextData` used to initialize            |
| `Refresh`  | `Context.refresh()` method succeeds                        | `ContextData` used to refresh               |
| `Publish`  | The collector accepts a batch, even if a later batch fails | `PublishEvent` for the accepted batch        |
| `Exposure` | `Context.get_treatment()` method succeeds on first exposure| `Exposure` enqueued for publishing          |
| `Goal`     | `Context.track()` method succeeds                          | `GoalAchievement` enqueued for publishing   |
| `Close`    | `Context.close()` method succeeds the first time           | `None`                                      |
| `Finalize` | Logged right after `Close` (cross-SDK name for the event)  | `None`                                      |

## Platform-Specific Examples

### Using with Flask

```python
from flask import Flask, session, render_template
from sdk import ABsmartly, ContextConfig

app = Flask(__name__)

sdk = ABsmartly.create(
    endpoint="https://your-company.absmartly.io/v1",
    api_key="YOUR-API-KEY",
    application="website",
    environment="production"
)

@app.route('/')
def index():
    context_config = ContextConfig()
    context_config.units = {
        "session_id": session.get('session_id'),
        "user_id": session.get('user_id')
    }

    ctx = sdk.create_context(context_config)
    ctx.wait_until_ready()

    treatment = ctx.get_treatment("exp_test_experiment")

    if treatment == 0:
        return render_template('control.html')
    else:
        return render_template('treatment.html')
```

### Using with Django

```python
# settings.py
from sdk import ABsmartly

ABSMARTLY_SDK = ABsmartly.create(
    endpoint="https://your-company.absmartly.io/v1",
    api_key="YOUR-API-KEY",
    application="website",
    environment="production"
)

# views.py
from django.conf import settings
from django.shortcuts import render
from sdk import ContextConfig

def my_view(request):
    context_config = ContextConfig()
    context_config.units = {
        "session_id": request.session.session_key,
    }

    ctx = settings.ABSMARTLY_SDK.create_context(context_config)
    ctx.wait_until_ready()

    treatment = ctx.get_treatment("exp_test_experiment")

    context = {'treatment': treatment}
    return render(request, 'template.html', context)
```

### Using with FastAPI

```python
from fastapi import FastAPI, Request
from sdk import ABsmartly, ContextConfig
import uuid

app = FastAPI()

sdk = ABsmartly.create(
    endpoint="https://your-company.absmartly.io/v1",
    api_key="YOUR-API-KEY",
    application="website",
    environment="production"
)

@app.get("/")
async def root(request: Request):
    context_config = ContextConfig()
    context_config.units = {
        "session_id": str(uuid.uuid4()),
    }

    ctx = sdk.create_context(context_config)
    ctx.wait_until_ready_async().result()

    treatment = ctx.get_treatment("exp_test_experiment")

    return {"treatment": treatment}
```

## About A/B Smartly

**A/B Smartly** is the leading provider of state-of-the-art, on-premises, full-stack experimentation platforms for engineering and product teams that want to confidently deploy features as fast as they can develop them.
A/B Smartly's real-time analytics helps engineering and product teams ensure that new features will improve the customer experience without breaking or degrading performance and/or business metrics.

### Have a look at our growing list of clients and SDKs:
- [JavaScript SDK](https://www.github.com/absmartly/javascript-sdk)
- [Java SDK](https://www.github.com/absmartly/java-sdk)
- [PHP SDK](https://www.github.com/absmartly/php-sdk)
- [Swift SDK](https://www.github.com/absmartly/swift-sdk)
- [Vue2 SDK](https://www.github.com/absmartly/vue2-sdk)
- [Vue3 SDK](https://www.github.com/absmartly/vue3-sdk)
- [React SDK](https://www.github.com/absmartly/react-sdk)
- [Python3 SDK](https://www.github.com/absmartly/python3-sdk) (this package)
- [Go SDK](https://www.github.com/absmartly/go-sdk)
- [Ruby SDK](https://www.github.com/absmartly/ruby-sdk)
- [.NET SDK](https://www.github.com/absmartly/dotnet-sdk)
- [Dart SDK](https://www.github.com/absmartly/dart-sdk)
- [Flutter SDK](https://www.github.com/absmartly/flutter-sdk)
