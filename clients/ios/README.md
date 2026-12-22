# Meridian Motors Companion: iOS driver app

Meridian Motors Companion is the driver's app for the Connected Mobility (CMS) platform and its
companion Agentic Vehicle Experience (AVX) accelerator. The Fleet Manager console shows an operator
every vehicle in a fleet. This app shows one driver their own vehicle, and adds a voice assistant,
alerts, service booking and a car-buying journey.

> **Demonstration app.** It works against a deployed staging environment. Voice and the assistant
> features need the
> [Agentic Vehicle Experience](https://github.com/aws-solutions-library-samples/guidance-for-agentic-vehicle-experience-on-aws)
> backend. Claiming a vehicle, remote controls and live vehicle data need CMS.

| | |
|---|---|
| ![Sign in](docs/images/signin.png) | ![Vehicle health](docs/images/vehicle-health.png) |
| Sign-in. The demo driver's email is filled in for you. The password stays empty, so **Sign In** is disabled until you type one (or set `VSA_DEMO_PASSWORD`, see [Configuration](#configuration)). | Vehicle health. The score, what lowered it, and when it was last calculated are shown exactly as the platform reports them. The app doesn't recalculate them. |

## Features

- **Voice assistant**: talk to the assistant hands-free. It runs on Amazon Bedrock AgentCore with
  Amazon Nova 2 Sonic speech. A drawer shows which tools the assistant used and what they returned.
- **"Hey Meridian"**: an optional wake word that opens the assistant, already listening, while the
  app is open. "Hey Siri, ask Meridian" does the same from the lock screen. See
  ["Hey Meridian" wake word](#hey-meridian-wake-word).
- **Vehicle**: live vehicle data, vehicle state, trip history and health detail.
- **Alerts**: trouble codes, safety events, triage results and the assistant's findings for your own
  vehicle, including service recommendations you can book in one tap.
- **Push notifications**: three kinds (safety, coverage, service), each with its own on/off switch.
  Service notifications have **Book** and **Ask** buttons.
- **Service booking**: service recommendations show on Home and the Alerts tab. When the dealer system
  (DMS) has a repair estimate, the app shows it word for word with its disclosure, plus **See what's
  in it** for the itemised breakdown (demo prices are made up). **Book** books the dealer visit.
  **How urgent is this?** (or **Ask** on the notification) opens the assistant to talk it through.
- **Remote controls**: for example door locks, remote start, climate, hazards, find my car, charge
  door and panic. The buttons come from the platform's list of commands, so they aren't built into
  the app.
- **Service**: service history and appointment booking. **Book Service** opens the assistant with
  the request ready.
- **Buy**: browse, configure, see upgrade offers, leave your details and track an order. Shown only
  to tenants that turn it on.
- **Face ID / Touch ID**: unlocks your saved sign-in.
- **Tenant theming**: colours, logos and tab names come from the tenant's settings.

The AVX implementation guide's **The Companion App** chapter explains how the app is built: the voice
session, the finding and action formats, the configurator steps, and why.

## Prerequisites

- A Mac with Xcode 16 or later.
- An iOS 18.0 or later simulator or device.
- A deployed backend. Either accelerator on its own gives a working but partial app. A feature
  whose backend isn't set up is hidden rather than broken.
  1. [Connected Mobility (CMS)](../../README.md): vehicles, remote commands, live vehicle data.
  2. [Agentic Vehicle Experience (AVX)](https://github.com/aws-solutions-library-samples/guidance-for-agentic-vehicle-experience-on-aws):
     the assistant, its API, findings, and the buying journey.

The app itself uses only Apple frameworks. The test target uses one Swift package
(`swift-snapshot-testing` 1.17.6), which Xcode downloads the first time you open the project.

## Configuration

You point the app at your deployment with build settings, not by editing Swift code. The settings
live in `.xcconfig` files in `MeridianMotorsCompanion/Config/`:

- `Staging.xcconfig` (used by Debug builds) and `Release.xcconfig` (used by Release builds) are in
  git and hold placeholders only, such as `<REPLACE_WITH_USER_POOL_ID>` and `YOUR_REST_API_ID`.
  Don't put real values in them.
- `Staging.local.xcconfig` and `Release.local.xcconfig` hold your real values. Git ignores them.
  Each tracked file includes its `.local` file at the end, so your values replace the placeholders.

### First-time setup

1. Copy the template (and `Release.local.xcconfig.example` too if you make Release builds):

   ```bash
   cp clients/ios/MeridianMotorsCompanion/Config/Staging.local.xcconfig.example \
      clients/ios/MeridianMotorsCompanion/Config/Staging.local.xcconfig
   ```

2. Fill in your values. The table below says where each one comes from.
3. In Xcode, choose **Product › Clean Build Folder** (⇧⌘K), then build and run. Without the clean,
   Xcode may keep the old values.

If the `.local` file is missing, the build still works, but the app runs with placeholders and
can't sign in. See [Reference § Configuration fallbacks](#configuration-fallbacks).

### Where each value comes from

| Setting | Where to find it |
|---|---|
| `VSA_AWS_REGION` | Your deployment's AWS Region |
| `VSA_REST_API_URL` | AVX stack `vsa-<stage>-api`, output `RestApiUrl` |
| `VSA_WS_API_URL` | AVX stack `vsa-<stage>-api`, output `WsApiUrl` |
| `VSA_AGENTCORE_RUNTIME_ARN` | The AVX voice runtime ARN, in the AVX repo's `.bedrock_agentcore.yaml` under `vsa_supervisor_bidi_<stage>` |
| `VSA_CMS_REST_API_URL` | CMS stack `cms-<stage>-ui`, output `APIEndpoint`. Leave empty to hide **claim a vehicle**. |
| `VSA_COMMANDS_API_URL` | CMS stack `cms-<stage>-commands`, output `CommandsApiUrl`. Leave empty to hide remote controls. |
| `VSA_TELEMETRY_WS_URL` | CMS stack `cms-<stage>-ui`, output `WebSocketEndpoint` |
| `VSA_USER_POOL_ID` | The CMS web console's Amazon Cognito user pool (stack `cms-<stage>-ui`, output `UserPoolId`). The app signs in to the same pool. |
| `VSA_USER_POOL_CLIENT_ID` | The app client on that pool that the iOS app uses |
| `VSA_IDENTITY_POOL_ID` | A Cognito identity pool that trusts that user pool. The app uses it to get AWS credentials for the voice connection. |
| `VSA_CONNECT_REGION` | Region of the Amazon Connect instance used to reach a human agent. This can differ from `VSA_AWS_REGION`; see [Reference](#amazon-connect-region). |
| `VSA_VEHICLE_360_BASE_URL`, `VSA_VEHICLE_360_FRAMES` | Optional 360° vehicle spin: the image folder and how many frames it has. Leave the count at `0` to turn it off. |
| `VSA_DEMO_PASSWORD` | Optional, Debug builds only. Fills in the demo driver's password. Put it only in your `.local` file. Release builds ignore it. |

To list a stack's outputs:

```bash
aws cloudformation describe-stacks \
  --stack-name vsa-<stage>-api \
  --query 'Stacks[0].Outputs' \
  --output table
```

## Build and run

```bash
open clients/ios/MeridianMotorsCompanion.xcodeproj
```

Use the `MeridianMotorsCompanion` scheme. Pick a simulator or device, then build (⌘B) and run (⌘R).

## Demo users

To fill a demo environment with data, run `make bootstrap-demo` from `deployment/` in this repo, then
the AVX seed step (see AVX `docs/DEPLOYMENT.md`). This creates one demo driver with a vehicle.

The app fills in that driver's email. The password isn't in this repository: set
`VSA_DEMO_PASSWORD` in your `.local` file, or type it. Release builds contain no demo password.

> To add another demo driver, create a new Cognito user. The driver, vehicle and tenant IDs on a
> Cognito user (`custom:driverId`, `custom:vehicleId`, `custom:tenantId`) can't be changed after the
> user is created. The email can, so renaming a driver's sign-in is safe.

## How it connects

The app talks to both accelerators. Most vehicle data comes through the AVX API, which reads it from
CMS and limits it to what the signed-in driver may see. The app calls three CMS services directly:

- the CMS main API, to claim the driver's assigned vehicle;
- the CMS commands API, for the list of remote commands and to send them;
- the CMS live-data WebSocket, for live vehicle data and alerts.

Voice goes over a separate signed WebSocket to the AVX voice runtime on AgentCore.

```
                       ┌──────────────────────────────┐
      Cognito token    │  AVX REST API                │
   ┌────────────────── │  driver and vehicle,         │
   │                   │  trips, safety events,       │
   │                   │  triage, findings, booking,  │──┐
   │                   │  service centers, Buy        │  │  reads
   │                   └──────────────────────────────┘  │
   │                                                     ▼
┌──┴──────────┐                                  ┌──────────────────┐
│  iOS app    │        Signed WebSocket          │  CMS data        │
│             │ ──────────────────────────────►  │  (DynamoDB and   │
│             │  AVX voice runtime on AgentCore  │   Redis)         │
│             │  (Nova 2 Sonic)                  └──────────────────┘
│             │                                          ▲
│             │        Cognito token, direct             │
│             │ ─────────────────────────────────────────┘
└─────────────┘        • CMS main API: claim the assigned vehicle
                       • CMS commands API: command list and remote commands
                       • CMS live-data WebSocket: live data and alerts
```

What this means in practice:

- If AVX is down, most of the app stops working. If only the CMS commands API is misconfigured,
  only remote controls disappear.
- Sending a remote command doesn't mean the car did it. The platform answers "accepted", the app
  shows the command as in progress, and it confirms later from command history or from live data.
- The server, not the app, decides what a driver can see. A driver sees their own findings and
  vehicle, can command only that vehicle, and sees only the commands they sent.

## Troubleshooting

| Problem | Check |
|---|---|
| Network error on launch | `VSA_REST_API_URL` matches your deployed AVX API |
| Sign-in fails | The user pool ID and client ID match the pool the app points at. The error message says why. |
| Voice won't connect | `VSA_AGENTCORE_RUNTIME_ARN` is set, the runtime is deployed, and the identity pool trusts the user pool the app signs in to |
| Voice connects, then the assistant goes quiet | A tool took longer than the voice model's roughly 1-second limit. See the AVX guide's troubleshooting chapter. |
| No sound, app otherwise fine | The audio device reported a sample rate of zero. The session carries on as text by design. |
| No vehicle data | Seed the fleet with `make bootstrap-demo` from `deployment/` |
| No remote controls | `VSA_COMMANDS_API_URL` is empty, so the controls are hidden |
| Tabs or colours look wrong | The tenant's settings weren't found, so the app used defaults. The startup log shows which tenant ID it tried (`🏷️ TENANT:`). |
| Live chat with a person fails with HTTP 403 | `VSA_CONNECT_REGION` must be the Amazon Connect instance's Region. See [Reference](#amazon-connect-region). |

## "Hey Meridian" wake word

The wake word is off until the driver turns it on in **Account › Hands-free**. That is the only place
the app asks for the microphone for it. When it's on and the app hears "Hey Meridian", it plays a
short tone and opens the assistant, already listening, just like tapping the mic button.

- **When it listens**: only while the app is open and signed in. It stops during a phone call, while
  Siri or an alarm has the audio, and while the assistant, a customer-care chat or a callback is
  open. While it listens, the app shows "Listening for “Hey Meridian”" at the top of every screen,
  and iOS shows its orange microphone dot.
- **With the phone locked**: iOS doesn't let an app keep the microphone on in the background, so use
  **"Hey Siri, ask Meridian"**. The app opens listening once the phone is unlocked. If it needs a
  sign-in first, it waits up to 60 seconds. Signing out cancels the wait.
  <!-- verify: git grep -n "case .siri: return\|WakeWordRouter.shared.clear()" -- clients/ios/MeridianMotorsCompanion -->
- **Privacy**: a small model on the phone (`MeridianMotorsCompanion/Resources/HeyMeridian.mlmodel`)
  listens for the phrase. Its audio never leaves it, and the assistant's own recording starts only
  after the phrase is heard. A critical-fault alert that opens the assistant never starts a listening
  session through the wake word.
- **Accuracy**: tested only on synthetic voices from Amazon Polly that the model hadn't trained on.
  On the iOS simulator it caught 278 of 280 phrases and never woke by mistake in 0.9 hours of
  ordinary conversation. On a Mac test with road noise (10 dB signal-to-noise), it caught 90 %.
  A phrase like "Hey, Meridian of Portland …" usually wakes it too, because it contains the words.
  Real voices, real cars and a phone's microphone haven't been tested yet.
- **Retraining the model**: see [`scripts/wakeword/README.md`](scripts/wakeword/README.md).

## Reference

### Configuration fallbacks

`VSAConfig.swift` reads each setting through `Info.plist`. It treats a value as missing when it's
empty, still a `$(VSA_…)` reference, or a placeholder (starting with `<REPLACE_` or `YOUR_`, or
containing the all-zero ID `00000000-0000-0000-0000-000000000000`). A missing value falls back to a
placeholder built into the code: an endpoint like `https://your-api-id.execute-api.us-east-1.amazonaws.com/prod`,
an ARN with account `000000000000`, a pool ID `<REPLACE_WITH_USER_POOL_ID>`. No real deployment
values are built in. So without your `.local` file the app starts but can't reach a backend or sign
in. The two optional APIs (`VSA_CMS_REST_API_URL`, `VSA_COMMANDS_API_URL`) have no fallback: a
missing value hides the feature.

The tracked xcconfig files also set `APS_ENVIRONMENT` (`development` for Debug, `production` for
Release). To receive push notifications on the simulator, set `DEVELOPMENT_TEAM` to your Apple Team
ID in `Staging.local.xcconfig`; the `.example` file explains the requirements.

URLs in xcconfig files must be written as `https:/$()/host/path`, because `//` starts a comment.

### Amazon Connect Region

The Amazon Connect instance used to reach a human agent can be in a different Region from the rest of
the deployment. Set `VSA_CONNECT_REGION` to the instance's Region. The chat token Connect issues works
only in that Region, and a wrong Region fails with HTTP 403 "explicit deny", which looks like a
permissions problem but isn't.

### Notifications, buttons and open reasons

<!-- verify: grep -n "case .* = \"AVX_" clients/ios/MeridianMotorsCompanion/Services/NotificationConsentService.swift -->
**Notification categories (3)**: `AVX_SAFETY`, `AVX_COVERAGE`, `AVX_SERVICE`

<!-- verify: grep -n 'identifier: "' clients/ios/MeridianMotorsCompanion/Services/NotificationConsentService.swift -->
**Buttons per category**:
- `AVX_SAFETY`: none. Tapping a critical (P0) notification opens the assistant with open reason `p0_push`.
- `AVX_COVERAGE`: none. Tapping opens the finding on the Alerts tab.
- `AVX_SERVICE`: two, `BOOK` and `ASK` (both open the app). Tapping the notification itself opens
  the booking sheet.

<!-- verify: grep -n '"p0_push"\|"service_rec"' clients/ios/MeridianMotorsCompanion/Services/AVXDeepLinkRouter.swift -->
**Open reasons (2)**: `p0_push` (critical notification), `service_rec` (service recommendation
**Ask** or **How urgent is this?**)

<!-- verify: grep -n "conciergeService\|serviceRecommendationCard" clients/ios/MeridianMotorsCompanion/Views/AVX/AVXCardsTab.swift clients/ios/MeridianMotorsCompanion/Views/HomeTabView.swift -->
**Tabs showing findings (2)**: Alerts (every kind; `concierge.service` findings show as
`ServiceRecommendationCard`) and Home (the newest `concierge.service` finding, if it hasn't expired).

**Booking call**: **Book** sends `POST /book/recommendation` to the AVX API, which books the visit in
DMS.

### Diagnostic logs

The voice flow logs enough to rebuild what happened from one capture. Each part of the app uses its
own prefix:

| Prefix | Part of the app |
|---|---|
| `🎤 VOICE:` | `VoiceSessionViewModel`: session states, connect and disconnect, sent text, tool results, watchdog |
| `🎤 ATV:` | `AssistantTabView`: task lifecycle, view-model setup, first message |
| `🎤 MTV:` | `MainTabView`: opening and closing the assistant |
| `🎤 CAPTURE:` | `AudioCapture`: microphone capture |
| `👂 WAKE:` | Wake word: status changes, listening start and stop, detections, listen requests |
| `🎤 BIDI:` | `VSABidiClient`: voice WebSocket connection and sends |
| `🎤 CRED:` | `AwsCredentialProvider`: getting AWS credentials from the identity pool |
| `🔐 AUTH:` | `AuthService`, `SignInView`, saved sign-in: sign-in start and result, Cognito status and error type, refresh-token revoke on sign-out |
| `🏷️ TENANT:` | Loading tenant settings, including fallback warnings |
| `💬 CHAT:`, `💬 CONNECT:` | `ConnectChatClient`: Amazon Connect chat |
| `💬 HANDOFF:` | `VoiceSessionViewModel`: handing the conversation to a human agent |

To capture logs from a running simulator:

```bash
xcrun simctl spawn booted log stream --style syslog 2>/dev/null \
  | grep -E '🎤|👂|💬|🏷️|🔐|MeridianMotorsCompanion' \
  | tee /tmp/ios-voice.log
```

Use `--style syslog`, not `--predicate`. A predicate filter misses `NSLog` output from an app started
with `simctl launch`, so an empty result doesn't mean the logging is missing.

The logs never contain tokens, secret keys or session tokens (only their lengths). Access key IDs
appear as a short prefix only. Sign-in and credential logs never contain the email, the password or a
response body; a Cognito failure logs the HTTP status and Cognito's error type (for example
`NotAuthorizedException`) only. That makes a log a customer sends you safe to read.

Signing out deletes the tokens on the phone first, then revokes the refresh token with Cognito
`RevokeToken` in the background, so sign-out works offline. A sign-in that replaces a pair left from an
earlier session (for example after a force-quit) revokes that pair's refresh token too. An ID token
already issued stays valid until it expires (1 hour).

### Brand assets

A script makes the app icon and wordmark from the original artwork. Don't edit its output by hand.
Run it from `clients/ios`:

```bash
swift scripts/make-brand-assets.swift
```

The launch screen and splash use the one-line wordmark, because the animated intro is one line and a
two-line image would jump at the switch. The app icon uses the two-line version, because the one-line
wordmark squeezed into a square is unreadably small. The script refuses the wrong source image, and
draws the two-line version as one piece rather than rebuilding it from the one-line one; both
mistakes have shipped before. The original artwork isn't included in the public release.

### Project layout

```
MeridianMotorsCompanion/
├── Config/          # VSAConfig and the xcconfig files: point the app at your deployment here
├── Api/             # API clients and data formats (AVX, CMS, Buy, commands, triage)
├── Auth/            # Cognito sign-in, Face ID / Touch ID, keychain
├── Voice/           # Voice session, voice WebSocket, audio in and out, Connect chat,
│                    # wake word (WakeWord*.swift)
├── Resources/       # Vehicle images and the HeyMeridian.mlmodel wake word model
├── Telemetry/       # Live vehicle data WebSocket (and a mock for working offline)
├── Views/           # Screens by tab; Views/Acquire/ is the Buy journey, Steps/ the configurator
├── Services/        # Notification consent, badges, notification links
├── Theming/         # Tenant colours and logos
├── UI/              # Layout helpers and kiosk mode
└── Models/          # Data models
```

`Presenter/` and `DemoClips/` support scripted demos, not normal use. Tests are in
`MeridianMotorsCompanionTests/`.
