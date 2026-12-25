// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaCampaignCreateForm — create an OTA campaign (SDV OTA v1a T7.3).
 *
 * Builds exactly the `CreateCampaignBody` shape `POST /campaigns` takes
 * (services/ota/transitions.py create_campaign). Client validation is for
 * clarity only; the API validates every field again and a 400 is shown via
 * `describeOtaError`. Optional ids (software campaign, recall) are omitted when
 * blank, never sent as "".
 */

import Alert from "@cloudscape-design/components/alert";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Textarea from "@cloudscape-design/components/textarea";
import React, { useRef, useState } from "react";

import {
  createCampaign,
  describeOtaError,
  type Channel,
  type CreateCampaignBody,
} from "../../../api/otaClient";

export interface OtaCampaignCreateFormProps {
  onCreated(id: string): void;
  onCancel(): void;
  fetchImpl?: typeof fetch;
}

interface WaveRow {
  size: string;
  rate: string;
}

const CHANNEL_OPTIONS = [
  { label: "DEV", value: "DEV" },
  { label: "QA", value: "QA" },
  { label: "PROD", value: "PROD" },
];

const SHA256_RE = /^[0-9a-f]{64}$/;
const INT_RE = /^\d+$/;
const DECIMAL_RE = /^\d+(\.\d+)?$/;
const NUMBER_RE = /^\d+(\.\d+)?$/;

type Errors = Record<string, string>;

/** Parse `TARGET=version` lines. Returns the map, or an error string. */
export function parseCurrentVersions(text: string): Record<string, string> | string {
  const out: Record<string, string> = {};
  const lines = text.split("\n").map((l) => l.trim()).filter((l) => l !== "");
  for (const line of lines) {
    const eq = line.indexOf("=");
    if (eq <= 0 || eq === line.length - 1) return `Line "${line}" is not TARGET=version.`;
    const target = line.slice(0, eq).trim();
    const version = line.slice(eq + 1).trim();
    if (!target || !version) return `Line "${line}" is not TARGET=version.`;
    out[target] = version;
  }
  return out;
}

export default function OtaCampaignCreateForm({ onCreated, onCancel, fetchImpl }: OtaCampaignCreateFormProps) {
  const [campaignId, setCampaignId] = useState("");
  const [bundleId, setBundleId] = useState("");
  const [bundleVersion, setBundleVersion] = useState("");
  const [model, setModel] = useState("");
  const [channel, setChannel] = useState<{ label: string; value: string } | null>(null);
  const [manifestSha256, setManifestSha256] = useState("");
  const [cohortModel, setCohortModel] = useState("");
  const [currentVersions, setCurrentVersions] = useState("");
  const [vins, setVins] = useState("");
  const [waves, setWaves] = useState<WaveRow[]>([{ size: "", rate: "" }]);
  const [minSocPct, setMinSocPct] = useState("");
  const [maxSpeedKph, setMaxSpeedKph] = useState("");
  const [requireParked, setRequireParked] = useState(false);
  const [maxFailureRate, setMaxFailureRate] = useState("");
  const [maxCriticalEvents, setMaxCriticalEvents] = useState("");
  const [minTerminal, setMinTerminal] = useState("");
  const [watchWindowMin, setWatchWindowMin] = useState("");
  const [includeLateJoiners, setIncludeLateJoiners] = useState(false);
  const [softwareCampaignId, setSoftwareCampaignId] = useState("");
  const [recallCampaignId, setRecallId] = useState("");

  const [errors, setErrors] = useState<Errors>({});
  const [serverError, setServerError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const inFlight = useRef(false);

  function validate(): { body: CreateCampaignBody | null; errs: Errors } {
    const errs: Errors = {};
    const req = (key: string, v: string, label: string) => {
      if (!v.trim()) errs[key] = `${label} is required.`;
    };
    req("campaignId", campaignId, "Campaign id");
    req("bundleId", bundleId, "Bundle id");
    req("bundleVersion", bundleVersion, "Bundle version");
    req("model", model, "Model");
    req("cohortModel", cohortModel, "Cohort model");
    if (!channel) errs.channel = "Channel is required.";
    if (!SHA256_RE.test(manifestSha256.trim())) {
      errs.manifestSha256 = "Manifest SHA-256 must be 64 lowercase hex characters.";
    }
    const cv = parseCurrentVersions(currentVersions);
    if (typeof cv === "string") errs.currentVersions = cv;

    const parsedWaves: { wave: number; size: number; ratePerSecond: number }[] = [];
    if (waves.length === 0) errs.waves = "At least one wave is required.";
    waves.forEach((w, i) => {
      const size = w.size.trim();
      const rate = w.rate.trim();
      if (!INT_RE.test(size) || Number(size) < 1) {
        errs[`wave${i}Size`] = "Size must be a whole number of at least 1.";
      }
      if (!NUMBER_RE.test(rate) || Number(rate) <= 0) {
        errs[`wave${i}Rate`] = "Rate must be a number greater than 0.";
      }
      parsedWaves.push({ wave: i + 1, size: Number(size), ratePerSecond: Number(rate) });
    });

    const soc = minSocPct.trim();
    if (!INT_RE.test(soc) || Number(soc) > 100) errs.minSocPct = "Min SoC must be a whole number 0-100.";
    const speed = maxSpeedKph.trim();
    if (speed && (!INT_RE.test(speed) || Number(speed) > 250)) {
      errs.maxSpeedKph = "Max speed must be a whole number 0-250.";
    }
    const rate = maxFailureRate.trim();
    if (!DECIMAL_RE.test(rate) || Number(rate) > 1) {
      errs.maxFailureRate = "Max failure rate must be a decimal between 0 and 1, e.g. 0.05.";
    }
    if (!INT_RE.test(maxCriticalEvents.trim())) errs.maxCriticalEvents = "Must be a whole number.";
    if (!INT_RE.test(minTerminal.trim())) errs.minTerminal = "Must be a whole number.";
    const watch = watchWindowMin.trim();
    if (!INT_RE.test(watch) || Number(watch) < 1) errs.watchWindowMin = "Watch window must be at least 1 minute.";

    if (Object.keys(errs).length > 0 || typeof cv === "string" || !channel) return { body: null, errs };

    const vinList = vins.split("\n").map((v) => v.trim()).filter((v) => v !== "");
    const cohort: NonNullable<CreateCampaignBody["cohort"]> = {
      model: cohortModel.trim(),
      currentVersions: cv,
      ...(vinList.length > 0 ? { vins: vinList } : {}),
    };
    const rules: Record<string, unknown> = {
      minSocPct: Number(soc),
      ...(speed ? { maxSpeedKph: Number(speed) } : {}),
      requireParked,
    };
    const swId = softwareCampaignId.trim();
    const rcId = recallCampaignId.trim();
    const body: CreateCampaignBody = {
      campaignId: campaignId.trim(),
      bundleId: bundleId.trim(),
      bundleVersion: bundleVersion.trim(),
      model: model.trim(),
      channel: channel.value as Channel,
      manifestSha256: manifestSha256.trim(),
      cohort,
      waves: parsedWaves,
      rules,
      thresholds: {
        maxFailureRate: rate,
        maxCriticalEvents: Number(maxCriticalEvents.trim()),
        minTerminal: Number(minTerminal.trim()),
      },
      watchWindowMs: Number(watch) * 60_000,
      includeLateJoiners,
      ...(swId ? { softwareCampaignId: swId } : {}),
      ...(rcId ? { recallCampaignId: rcId } : {}),
    };
    return { body, errs };
  }

  async function submit() {
    if (inFlight.current) return;
    const { body, errs } = validate();
    setErrors(errs);
    if (!body) return;
    inFlight.current = true;
    setSubmitting(true);
    setServerError(null);
    try {
      const created = await createCampaign(body, fetchImpl ?? fetch);
      if (created === null) {
        setServerError("OTA API not configured");
        return;
      }
      onCreated(created.campaignId ?? body.campaignId);
    } catch (err) {
      setServerError(describeOtaError(err));
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  }

  const updateWave = (i: number, patch: Partial<WaveRow>) =>
    setWaves((ws) => ws.map((w, j) => (j === i ? { ...w, ...patch } : w)));

  const text = (
    key: string,
    label: string,
    value: string,
    set: (v: string) => void,
    opts: { description?: string; constraint?: string } = {},
  ) => (
    <FormField label={label} errorText={errors[key]} description={opts.description}
      constraintText={opts.constraint}>
      <Input data-testid={`ota-campaign-form-${key}`} value={value} onChange={({ detail }) => set(detail.value)} />
    </FormField>
  );

  return (
    <form
      data-testid="ota-campaign-form"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <Form
        header={<Header variant="h2">Create campaign</Header>}
        errorText={serverError ?? undefined}
        actions={
          <SpaceBetween size="xs" direction="horizontal">
            <Button formAction="none" variant="link" data-testid="ota-campaign-form-cancel" onClick={onCancel}>
              Cancel
            </Button>
            <Button variant="primary" data-testid="ota-campaign-form-submit" loading={submitting}
              disabled={submitting}>
              Create campaign
            </Button>
          </SpaceBetween>
        }
      >
        <SpaceBetween size="l">
          <ColumnLayout columns={2}>
            {text("campaignId", "Campaign id", campaignId, setCampaignId)}
            <FormField label="Channel" errorText={errors.channel}>
              <Select
                data-testid="ota-campaign-form-channel"
                selectedOption={channel}
                options={CHANNEL_OPTIONS}
                placeholder="Choose a channel"
                onChange={({ detail }) => setChannel(detail.selectedOption as { label: string; value: string })}
              />
            </FormField>
            {text("bundleId", "Bundle id", bundleId, setBundleId)}
            {text("bundleVersion", "Bundle version", bundleVersion, setBundleVersion)}
            {text("model", "Model", model, setModel)}
            {text("manifestSha256", "Manifest SHA-256", manifestSha256, setManifestSha256,
              { constraint: "64 lowercase hex characters." })}
          </ColumnLayout>

          <Header variant="h3">Cohort</Header>
          <ColumnLayout columns={3}>
            {text("cohortModel", "Cohort model", cohortModel, setCohortModel)}
            <FormField label="Current versions" errorText={errors.currentVersions}
              description="One TARGET=version per line.">
              <Textarea data-testid="ota-campaign-form-currentVersions" value={currentVersions}
                onChange={({ detail }) => setCurrentVersions(detail.value)} />
            </FormField>
            <FormField label="VINs (optional)" description="One per line.">
              <Textarea data-testid="ota-campaign-form-vins" value={vins}
                onChange={({ detail }) => setVins(detail.value)} />
            </FormField>
          </ColumnLayout>

          <Header variant="h3">Waves</Header>
          <SpaceBetween size="s">
            {errors.waves && <Alert type="error">{errors.waves}</Alert>}
            {waves.map((w, i) => (
              <ColumnLayout columns={3} key={i}>
                <FormField label={`Wave ${i + 1} size`} errorText={errors[`wave${i}Size`]}>
                  <Input data-testid={`ota-campaign-form-wave-${i}-size`} value={w.size}
                    onChange={({ detail }) => updateWave(i, { size: detail.value })} />
                </FormField>
                <FormField label={`Wave ${i + 1} rate per second`} errorText={errors[`wave${i}Rate`]}>
                  <Input data-testid={`ota-campaign-form-wave-${i}-rate`} value={w.rate}
                    onChange={({ detail }) => updateWave(i, { rate: detail.value })} />
                </FormField>
                <FormField label=" ">
                  <Button formAction="none" data-testid={`ota-campaign-form-wave-${i}-remove`}
                    disabled={waves.length <= 1}
                    onClick={() => setWaves((ws) => ws.filter((_, j) => j !== i))}>
                    Remove wave
                  </Button>
                </FormField>
              </ColumnLayout>
            ))}
            <Button formAction="none" data-testid="ota-campaign-form-add-wave"
              onClick={() => setWaves((ws) => [...ws, { size: "", rate: "" }])}>
              Add wave
            </Button>
          </SpaceBetween>

          <Header variant="h3">Rules and thresholds</Header>
          <ColumnLayout columns={3}>
            {text("minSocPct", "Min state of charge %", minSocPct, setMinSocPct, { constraint: "0-100." })}
            {text("maxSpeedKph", "Max speed kph (optional)", maxSpeedKph, setMaxSpeedKph, { constraint: "0-250." })}
            <FormField label="Parked">
              <Checkbox data-testid="ota-campaign-form-requireParked" checked={requireParked}
                onChange={({ detail }) => setRequireParked(detail.checked)}>
                Require parked
              </Checkbox>
            </FormField>
            {text("maxFailureRate", "Max failure rate", maxFailureRate, setMaxFailureRate,
              { constraint: "Decimal, e.g. 0.05." })}
            {text("maxCriticalEvents", "Max critical events", maxCriticalEvents, setMaxCriticalEvents)}
            {text("minTerminal", "Min terminal vehicles", minTerminal, setMinTerminal)}
            {text("watchWindowMin", "Watch window minutes", watchWindowMin, setWatchWindowMin)}
            <FormField label="Late joiners">
              <Checkbox data-testid="ota-campaign-form-includeLateJoiners" checked={includeLateJoiners}
                onChange={({ detail }) => setIncludeLateJoiners(detail.checked)}>
                Include late joiners
              </Checkbox>
            </FormField>
          </ColumnLayout>

          <Header variant="h3">Links (optional)</Header>
          <ColumnLayout columns={2}>
            {text("softwareCampaignId", "Software campaign id", softwareCampaignId, setSoftwareCampaignId)}
            {text("recallCampaignId", "Recall id", recallCampaignId, setRecallId,
              { constraint: "Checked against ADP's recalls: the recall must exist and cover this model." })}
          </ColumnLayout>
        </SpaceBetween>
      </Form>
    </form>
  );
}
