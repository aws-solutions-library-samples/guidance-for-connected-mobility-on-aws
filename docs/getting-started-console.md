# Getting started with the web console

A first walk through the Guidance after you deploy it: sign in, drive a simulated car, look at the data model it
reports against, watch its telemetry, trips and alerts arrive, and stop it again. It takes about 20 minutes.

The examples use the stage `staging` in `us-west-2`; use your own stage name and Region. Each step says where to
click, what you should see, and what to do if you don't.

**Before you start**, you need:

- A deployment made with `make deploy` (all five phases) or `make deploy-all`
  ([README § Deployment Steps](../README.md#deployment-steps)). Its last phase creates **Getting Started Fleet**, three
  enrolled cars (an EV, a gasoline car and a diesel) that the demo user can see and drive. `make bootstrap-demo`
  is optional: it adds more fleets and two years of history, which the demo user doesn't see until you add those
  fleets to it ([deployment reference § Account provisioning](deployment-reference.md#account-provisioning)).
- The AWS CLI signed in to the deployment's account.
- For steps 2 and 4 only: the Connected Services portal, which the deploy phases don't include
  ([deployment guide § Optional stacks](DEPLOYMENT.md#optional-stacks)).

## 1. Sign in to the web console

1. Get the console's address:

   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-ui --region us-west-2 \
     --query 'Stacks[0].Outputs[?OutputKey==`CloudFrontURL`].OutputValue' --output text
   ```

2. Get the demo user's password. The deploy generates it and keeps it in AWS Secrets Manager:

   ```bash
   aws secretsmanager get-secret-value --secret-id cms-staging-demo-user-password \
     --query SecretString --output text --region us-west-2
   ```

3. The deploy puts `FleetManager@example.com` in the `fleet-operator` group with **Getting Started Fleet** in its
   `custom:fleetIds`, so it sees and drives that fleet's three cars.

   The demo user is deliberately not an administrator. The administrator's screens (**User Management**, the
   **Simulation** page for several cars at once) need a user in `platform-admin`; create a separate one for that
   ([deployment reference § Account provisioning](deployment-reference.md#account-provisioning)).

4. Open the address in a browser and sign in with `FleetManager@example.com` and the password.

**You should see** the **Fleet Intelligence** overview, with the navigation on the left: **Vehicles**, **Fleet
Map**, **Fleets**, **Drivers**, **Service**, **Safety** and more. Some overview tiles say *Unavailable*: they read
cost, recall and utilization data from the paired Guidance for Automotive Data Platform on AWS, and stay that way
until you pair it ([Fleet Intelligence prerequisites](deployment-reference.md#fleet-intelligence-prerequisites)).

**If you don't:**

- *Sign-in fails:* check that you copied the whole password (24 characters). To set a new one, see
  [deployment reference § Demo credential rotation](deployment-reference.md#demo-credential-rotation).
- *You're signed in but **Vehicles** shows 0 vehicles:* the deploy's last phase didn't run or failed (it prints
  "First-run fleet ready"). Run `make seed-first-run-fleet DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2` from
  `deployment/`, then sign out (user menu, top right) and sign in again: a change to the user takes effect at the
  next sign-in.
- *The page doesn't load:* a CloudFront change takes a few minutes after a deploy. Try again, and check that the
  `cms-staging-ui` stack is `CREATE_COMPLETE` or `UPDATE_COMPLETE`.

## 2. Sign in to the Connected Services portal (optional)

The Connected Services portal is the carmaker's side of the Guidance: connectivity, software updates, diagnostics
and the vehicle data model. Skip this step if you didn't deploy it.

1. Get its address:

   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-connected-services-ui --region us-west-2 \
     --query 'Stacks[0].Outputs[?OutputKey==`DistributionDomainName`].OutputValue' --output text
   ```

   If you gave the portal a custom domain, the stack's `CallbackOrigin` output shows it.

2. The portal uses the same user pool as the console but admits only members of the `connected-services` group.
   Add the demo user (with `POOL_ID` from step 1):

   ```bash
   aws cognito-idp admin-add-user-to-group --user-pool-id "$POOL_ID" --region us-west-2 \
     --username FleetManager@example.com --group-name connected-services
   ```

3. Open `https://<address>` and sign in with the same email and password.

**You should see** the **Command Center**: tiles for safety, software updates, connectivity, recalls, warranty and
more, and the portal's areas in the navigation (**Connectivity**, **Software**, **Population Diagnostics**,
**Data Model** and others).

**If you don't:**

- *An Unauthorized page:* the user isn't in `connected-services`, or you signed in before adding it. Sign out and
  in again.
- *Only a single sign-on button, no email and password:* the portal was deployed with password sign-in turned
  off. Sign in through your identity provider, or see
  [deployment reference § Connected Services portal](deployment-reference.md#connected-services-portal-connectedservicesuistack).

Subscribers (partners who receive vehicle data) are separate accounts, created through the subscription API
(`POST /admin/subscribers`, `connected-services` group; see the
[subscription plane README](../services/connectors/subscriptions/README.md)). CMS's own subscriber account is set up
as in [Connected Services consumer](connected-services-consumer.md).

## 3. Start the fleet simulator and watch a car move

The simulator drives demo cars on Amazon ECS. Each simulated car runs its own FleetWise Edge agent, which reads
the car's virtual CAN bus and uploads the signals its campaigns ask for, the same way an agent in a real car does.
You start it from the console; nothing runs on your machine.

1. Choose **Vehicles**, then a car's VIN to open its page.
2. Choose the **Simulation** tab, then **Trip Simulator**. Only cars with an onboard agent have a **Simulation**
   tab; if this car has none, go back and open another.
3. In the **Trip Simulator** dialog, leave **Source** at **FWE Agent**, pick a **City**, and set **Route Length**
   to **Short (~2.5 min, 10 points)**. To see an alert in step 5, pick one item in **Safety Events**, for example
   *Harsh cornering detected*. Leave **Maintenance Events** empty for now.
4. Choose **Start Trip**.

**You should see**, within about 30 seconds:

- The simulator log pane (on the left) naming the run, **Simulation <id>**, and the agent log pane (on the right)
  streaming the FleetWise Edge agent's log as it connects, receives its decoder manifest and collection schemes,
  and starts collecting. The **Stop** button above each log pane only pauses that log.
- **Stop Agent** in place of **Start Agent** once the agent is up.
- The status under the car's name change from **History only** to **Live** with a fresh **Last seen** time.
- On **Fleet Map**, the car's marker in the city you picked (choose **Refresh** if the map was already open).
  The map can take 30 seconds to draw its markers.

To drive several cars at once, use the **Simulation** page instead (an administrator's screen): under **New
Simulation**, choose **Select Vehicles**, tick the cars, choose **Confirm**, set the mode and route, and choose
**Start Simulation**.

**If you don't:**

- *The **Trip Simulator** button says **Simulator Offline**:* the console can't reach the simulation API. Check
  that `cms-staging-simulation` is deployed, and that **Settings** › **Simulation** shows **Current mode** *Cloud
  (ECS Fargate)* and **Cloud endpoint** *Configured*.
- *"This vehicle has no IoT certificate" and the buttons are disabled:* choose **Provision certificate** on the
  same tab, then start again.
- *"All 10 simulated-car slots are in use":* at most 10 simulated cars with an agent can run at once. Stop another
  car's agent (step 6), or choose **MQTT Direct** as the **Source**: it publishes the car's data straight to AWS IoT
  Core without an agent, so it needs no slot, but it skips the FleetWise Edge path.
- *"Cannot start simulation: … has no active telemetry campaign":* no running campaign covers the car, its fleet
  or all cars, so the agent would connect and send nothing. Assign a campaign to the car in the portal (**Data
  Model** › **Data Collection Campaigns** › **Assign campaign**), or with `deployment/scripts/deploy_vehicle_campaign.py`,
  then start again.
- *The car never shows **Live**:* in the agent log pane, look for `Connection completed successfully`.
  [Deployment reference § FWE Agent troubleshooting](deployment-reference.md#fwe-agent-troubleshooting) lists what
  else to check.

## 4. Look at the data model

The data model says what a car can report and how its raw bus data turns into signals. It lives in the Connected
Services portal, under **Data Model**:

- **Vehicle Models:** the car platforms (the deploy seeds seven Meridian models), each with its status, decoder
  manifest, signal count and ECUs. Choose a model to see its details.
- **Signal Catalog:** every signal, grouped by VSS branch (VSS is the COVESA Vehicle Signal Specification naming
  scheme). Choose a signal to see its details.
- **Decoder Manifests:** one per model; each says where on the CAN bus each signal is and how to scale it.
- **Data Collection Campaigns:** which signals each car collects, how often or on what condition, and which cars
  each campaign is assigned to.
- **Critical Events:** the rules that raise an urgent alert (crash, tire blowout, overheating), and whether each is
  turned on. The deploy doesn't turn them on; see
  [deployment guide § Critical events](DEPLOYMENT.md#critical-events).

**If you don't see the portal**, you can skip this step; the rest of the walk-through uses the console only.
**If a list stays on *Loading*,** choose **Refresh**. An empty **Vehicle Models** or **Signal Catalog** list means
the deploy's Seeds phase didn't finish; run `make phase-seeds DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2` from
`deployment/` and check its output.

## 5. See telemetry, trips and alerts arrive

Back in the console, on the simulated car's page:

- **Overview** tab: the car's latest readings (for example odometer and battery) with an **as of** time from
  today, plus open service items and recalls.
- **Trips & Safety** tab: the new trip at the top of **Trips** once the route ends, with driver, start time,
  duration, distance, average speed and score. **Safety events** below it lists the events the trip raised (the one
  you picked in step 3, and sometimes others the simulator adds), each with **View on map**.
- **Diagnostics** tab: **Diagnostic Trouble Codes** and the car's critical events. To see a trouble code, start another short trip with a
  **Maintenance Event** whose name ends in a code (for example `· P0520`).

Across the fleet:

- **Safety** lists safety events from every car, newest first, with the riskiest drivers and vehicles.
- **Service** lists maintenance alerts and open service items.

**If you don't:**

- *No new trip:* a trip appears when its route ends (about 2.5 minutes for **Short**). Reload the tab. If it still
  doesn't appear, the car's data isn't reaching the stream processors. The read-only validator in
  [deployment guide § Validate](DEPLOYMENT.md#validate) checks that the Flink applications are running and
  consuming.
- *No safety event:* events from a trip can take a minute after the trip to show. A trip without a picked
  **Safety Event** may raise none.

## 6. Stop the simulator

A single-car trip from the **Trip Simulator** ends by itself when its route ends, but the car's FleetWise Edge agent
keeps running so the next trip starts faster. A running agent holds one of the 10 simulated-car slots and keeps
part of an Amazon EC2 host busy, so stop it when you're done:

1. If the **Simulation** tab still shows **Stop Simulation <id>**, choose it.
2. Choose **Stop Agent**.

**You should see** **No FWE agent running for <VIN>** in the agent log pane, and **Start Agent** in place of
**Stop Agent**.

For runs you started on the **Simulation** page, choose **Stop** in the run's row under **Simulations**, then stop
each car's agent from its **Simulation** tab.

**If you don't:**

- ***Stop Agent** doesn't appear:* the agent has already stopped.

## Next steps

- [Simulation service](../services/simulation/README.md): scenarios, faults, campaigns, the simulator's API and
  running it on your own machine.
- [Features](features.md): what each console and portal screen does.
- [Deployment guide](DEPLOYMENT.md): optional stacks, validation, cost and tear-down.
