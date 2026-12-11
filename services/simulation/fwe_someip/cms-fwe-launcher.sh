#!/bin/sh
# Installed as /usr/bin/aws-iot-fleetwise-edge in the CMS agent image; the FWE binary itself is at
# /usr/libexec/aws-iot-fleetwise/aws-iot-fleetwise-edge.
#
# Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (D7). The task definition's command ends with
# `exec /usr/bin/aws-iot-fleetwise-edge <config>`. This launcher starts CMS's SOME/IP simulator in
# the background, then replaces itself with the agent, so the agent keeps the container's PID and
# its signals. Keeping the start here means a new agent image needs no task-definition change.
#
# The simulator is vsomeip's routing host ("routing": "someipigen" in the image's vsomeip.json):
# with service discovery off, local events reach the agent only when the service's provider is the
# routing host (observed 2026-12-02; docs/tech.md § "FWE edge interfaces"). The agent starts and runs
# without it (its SOME/IP proxies wait), and re-subscribes when it comes back, so the launcher
# restarts the simulator whenever it exits.
#
# Settings (environment variables; the defaults are set below, not in the image, which sets no
# CMS_* variable). CMS_SOMEIP_SIM=false leaves SOME/IP with no routing host: the agent runs without
# SOME/IP values and logs a vsomeip reconnect error about every 16 s.
#   CMS_SOMEIP_SIM        "true" to start the simulator (default true)
#   CMS_FWE_BIN           agent binary (default /usr/libexec/aws-iot-fleetwise/aws-iot-fleetwise-edge)
#   CMS_SOMEIP_SIM_CMD    simulator command (default python3 /usr/lib/cms-someip/cms_someip_sim.py)
#   CMS_SOMEIP_RESTART_S  pause before a restart (default 5)
set -eu

FWE_BIN="${CMS_FWE_BIN:-/usr/libexec/aws-iot-fleetwise/aws-iot-fleetwise-edge}"
SIM_CMD="${CMS_SOMEIP_SIM_CMD:-python3 /usr/lib/cms-someip/cms_someip_sim.py}"
RESTART_S="${CMS_SOMEIP_RESTART_S:-5}"

if [ "${CMS_SOMEIP_SIM:-true}" = "true" ]; then
    (
        while :; do
            echo "cms-fwe-launcher: starting SOME/IP simulator" >&2
            rc=0
            $SIM_CMD || rc=$?
            echo "cms-fwe-launcher: SOME/IP simulator exited ($rc); restarting in ${RESTART_S} s" >&2
            sleep "$RESTART_S"
        done
    ) &
fi

exec "$FWE_BIN" "$@"
