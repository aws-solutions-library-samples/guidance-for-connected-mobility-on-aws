# aws-vehicle-platform-shared

Code and contract files shared by the Connected Mobility (CMS) and Software-Defined Vehicles (SDV) guidance repos.
The platform contract says which SSM keys the platform writes under `/platform/<stage>/`, which Cognito groups
exist, which names core code uses for module resources, and which vehicle attributes the platform publishes. Both
repos read this one copy, so they can't drift apart.

## How it is used

CMS and SDV each include this repo as a git submodule at `shared/`. Python code puts `shared/python` on
`sys.path`; TypeScript code imports `shared/ts/contract.ts`. When a repo publishes its public mirror, the publish
step copies the submodule's files into `shared/` as plain files, so the mirror has no submodule.

## Layout

| Path | What it is |
|---|---|
| `contract/platform-contract.json` | The contract: SSM keys, synth-time core keys, module prefixes and extension keys, groups, extension names, vehicle attribute catalogue |
| `contract/platform-contract.schema.json` | JSON Schema (draft 2020-12) the contract is checked against |
| `python/cms_platform_runtime/` | Run-time code for Lambdas in both repos, standard library only: `route_catalog` (route owners and matcher), `vehicle_attributes` (the resolved attribute view) |
| `python/tests/` | Tests for the contract, the runtime package and the TypeScript generator |
| `tools/gen_contract_ts.py` | Writes `ts/contract.ts` from the contract; `--check` exits 1 when the file is out of date |
| `ts/contract.ts` | Generated. Do not edit by hand |
| `VERSION` | Version of this repo |

## Changing the contract

Edit `contract/platform-contract.json`, then regenerate the TypeScript file:

```bash
python3 tools/gen_contract_ts.py
```

### Cognito groups

Each entry in `groups` has a `kind`:

- `cdk`: core creates the group and writes `groups/<name>`.
- `external`: created outside CDK (by hand or by the IdP).
- `module`: a module creates it on the platform pool and names its owner in `module`, for example
  `{"name": "connectivity-admin", "kind": "module", "module": "sdv"}`. Only that module may create it
  (`CmsModule.add_group`) or name it on a portal screen (`CmsPortalModule`). Core writes no key for it, and core's
  admin user routes can't grant it.

## Tests

```bash
make test
```

This runs the Python tests (`pytest`, `jsonschema`) and `tools/gen_contract_ts.py --check`.
