# Epochvane

Start, follow and steer Epochvane agent runs from Paseo.

## How it works

The plugin talks to an Epochvane API (`epochvane serve`). Runs are executed by the Epochvane engine on Temporal; the plugin never runs agents itself.

- **Epochvane screen**: lists recent runs with phase and progress, and starts new runs for any configured project.
- **Run screen**: shows the run's status, review verdict and publication, a live activity log streamed from the engine, and Approve or Reject buttons when the run is waiting on a decision.
- **Notifications**: while enabled, the daemon polls the API every 10 seconds and notifies you once per pending decision.

## Setup

Run `epochvane serve` where the daemon can reach it, then set the API URL under the plugin's Connection settings (default `http://127.0.0.1:8787`).

## Data

The plugin sends run objectives and decisions to the configured Epochvane API and receives run status and events from it. Nothing is sent anywhere else.
