// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Create or edit a PM plan (AVX spec 2026-10-05 fi-fleet-health-stage-d, D6/D17).
 *
 * A plan is fleet-wide (scoped by powertrain, model and model-year range) or for one
 * vehicle. Creating sends `POST /pm/plans`; editing sends `PUT /pm/plans/{planId}`
 * with only the interval, scope and start date, because the route never changes a
 * plan's task or basis. The server takes the author from the token.
 */

import React, { useState } from "react";
import {
  Alert, Button, Container, Form, FormField, Header, Input, Multiselect, RadioGroup,
  Select, SpaceBetween,
} from "@cloudscape-design/components";
import { createPmPlan, updatePmPlan } from "../fleet-health/fleetHealthApi";
import { DISTANCE_UNIT_NAME } from "../../utils/units";
import {
  PM_BASIS_LABELS, PM_POWERTRAINS, PM_TASK_CODES, POWERTRAIN_LABELS, taskLabel, todayUtc,
  type PmBasis, type PmPlanAppliesTo, type PmPlanRow,
} from "./types";

export interface PmScheduleFormProps {
  fleetId: string;
  /** The plan being edited; undefined creates a new plan. */
  plan?: PmPlanRow;
  onSave: (saved: PmPlanRow) => void;
  onCancel: () => void;
}

const TASK_OPTIONS = PM_TASK_CODES.map((t) => ({ value: t, label: taskLabel(t) }));
const BASIS_OPTIONS = (Object.keys(PM_BASIS_LABELS) as PmBasis[]).map((b) => ({ value: b, label: PM_BASIS_LABELS[b] }));
const POWERTRAIN_OPTIONS = PM_POWERTRAINS.map((p) => ({ value: p, label: POWERTRAIN_LABELS[p] }));

const YEAR_RE = /^\d{4}$/;

export const PmScheduleForm: React.FC<PmScheduleFormProps> = ({ fleetId, plan, onSave, onCancel }) => {
  const editing = plan !== undefined;
  const a = plan?.appliesTo;
  const [taskCode, setTaskCode] = useState<string>(plan?.taskCode ?? "");
  const [basis, setBasis] = useState<string>(plan?.basis ?? "calendar");
  const [interval, setIntervalText] = useState<string>(plan ? String(plan.intervalValue) : "");
  const [scopeKind, setScopeKind] = useState<"fleet" | "vehicle">(a?.vehicleId ? "vehicle" : "fleet");
  const [vehicleId, setVehicleId] = useState(a?.vehicleId ?? "");
  const [powertrains, setPowertrains] = useState<string[]>(a?.powertrains ?? []);
  const [models, setModels] = useState((a?.models ?? []).join(", "));
  const [yearMin, setYearMin] = useState(a?.modelYearMin != null ? String(a.modelYearMin) : "");
  const [yearMax, setYearMax] = useState(a?.modelYearMax != null ? String(a.modelYearMax) : "");
  const [startDate, setStartDate] = useState(plan?.startDate ?? todayUtc());
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  /** The appliesTo body, or a field error. */
  function buildAppliesTo(errs: Record<string, string>): PmPlanAppliesTo | null {
    if (scopeKind === "vehicle") {
      if (!vehicleId.trim()) { errs.vehicleId = "Enter the vehicle ID."; return null; }
      return { vehicleId: vehicleId.trim(), powertrains: null, models: null, modelYearMin: null, modelYearMax: null };
    }
    const modelList = models.split(",").map((m) => m.trim()).filter(Boolean);
    if (yearMin && !YEAR_RE.test(yearMin)) errs.yearMin = "Enter a four-digit year.";
    if (yearMax && !YEAR_RE.test(yearMax)) errs.yearMax = "Enter a four-digit year.";
    if (yearMin && yearMax && YEAR_RE.test(yearMin) && YEAR_RE.test(yearMax) && Number(yearMin) > Number(yearMax)) {
      errs.yearMax = "The last model year is before the first.";
    }
    if (!powertrains.length && !modelList.length && !yearMin && !yearMax) {
      errs.scope = "Choose at least one powertrain, model or model year, or make it a one-vehicle plan.";
    }
    return {
      vehicleId: null,
      powertrains: powertrains.length ? powertrains : null,
      models: modelList.length ? modelList : null,
      modelYearMin: yearMin ? Number(yearMin) : null,
      modelYearMax: yearMax ? Number(yearMax) : null,
    };
  }

  const submit = async () => {
    const errs: Record<string, string> = {};
    if (!editing && !taskCode) errs.taskCode = "Choose a task.";
    const n = Number(interval);
    if (!/^\d+$/.test(interval.trim()) || !Number.isInteger(n) || n < 1) errs.interval = "Enter a whole number above zero.";
    if (!/^\d{4}-\d{2}-\d{2}$/.test(startDate)) errs.startDate = "Enter a date as YYYY-MM-DD.";
    const appliesTo = buildAppliesTo(errs);
    setErrors(errs);
    if (Object.keys(errs).length || !appliesTo) return;
    setSaving(true);
    setSaveError(null);
    const res = editing
      ? await updatePmPlan(plan.planId, fleetId, { intervalValue: n, appliesTo, startDate })
      : await createPmPlan({ fleetId, taskCode, basis, intervalValue: n, appliesTo, startDate });
    setSaving(false);
    if (!res.ok) {
      setSaveError(
        res.status === 403 ? "Your account can't change this fleet's plans."
          : res.status === 409 ? "A plan for this task and scope already exists. Edit that plan instead."
            : `The plan wasn't saved: ${res.message}`,
      );
      return;
    }
    const { ok: _ok, ...saved } = res;
    onSave(saved as PmPlanRow);
  };

  const unit = basis === "mileage" ? DISTANCE_UNIT_NAME : "days";

  return (
    <Container header={<Header variant="h2">{editing ? `Edit ${taskLabel(plan.taskCode).toLowerCase()} plan` : "New plan"}</Header>}>
      <Form
        actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onCancel}>Cancel</Button>
            <Button variant="primary" loading={saving} onClick={() => void submit()} data-testid="pm-plan-save">
              {editing ? "Save" : "Create plan"}
            </Button>
          </SpaceBetween>
        }
      >
        <SpaceBetween size="m">
          {saveError && <Alert type="error" data-testid="pm-plan-error">{saveError}</Alert>}
          <FormField label="Task" errorText={errors.taskCode}
            description={editing ? "A plan's task can't change; create a new plan instead." : undefined}>
            <Select
              disabled={editing}
              selectedOption={TASK_OPTIONS.find((o) => o.value === taskCode) ?? null}
              onChange={({ detail }) => setTaskCode(detail.selectedOption.value ?? "")}
              options={TASK_OPTIONS}
              placeholder="Choose a task"
            />
          </FormField>
          <FormField label="Basis" description={editing ? "A plan's basis can't change." : undefined}>
            <Select
              disabled={editing}
              selectedOption={BASIS_OPTIONS.find((o) => o.value === basis) ?? BASIS_OPTIONS[0]}
              onChange={({ detail }) => setBasis(detail.selectedOption.value ?? "calendar")}
              options={BASIS_OPTIONS}
            />
          </FormField>
          <FormField label={`Interval (${unit})`} errorText={errors.interval}>
            <Input value={interval} inputMode="numeric" onChange={({ detail }) => setIntervalText(detail.value)} />
          </FormField>
          <FormField label="Applies to">
            <RadioGroup
              value={scopeKind}
              onChange={({ detail }) => setScopeKind(detail.value as "fleet" | "vehicle")}
              items={[
                { value: "fleet", label: "Vehicles in this fleet that match" },
                { value: "vehicle", label: "One vehicle" },
              ]}
            />
          </FormField>
          {scopeKind === "vehicle" ? (
            <FormField label="Vehicle ID" errorText={errors.vehicleId}>
              <Input value={vehicleId} onChange={({ detail }) => setVehicleId(detail.value)} placeholder="VEH-…" />
            </FormField>
          ) : (
            <SpaceBetween size="s">
              {errors.scope && <Alert type="warning" data-testid="pm-plan-scope-error">{errors.scope}</Alert>}
              <FormField label="Powertrains">
                <Multiselect
                  selectedOptions={POWERTRAIN_OPTIONS.filter((o) => powertrains.includes(o.value))}
                  onChange={({ detail }) => setPowertrains(detail.selectedOptions.map((o) => o.value ?? ""))}
                  options={POWERTRAIN_OPTIONS}
                  placeholder="Any powertrain"
                />
              </FormField>
              <FormField label="Models" description="Comma-separated; leave blank for any model.">
                <Input value={models} onChange={({ detail }) => setModels(detail.value)} />
              </FormField>
              <SpaceBetween direction="horizontal" size="s">
                <FormField label="First model year" errorText={errors.yearMin}>
                  <Input value={yearMin} inputMode="numeric" onChange={({ detail }) => setYearMin(detail.value)} />
                </FormField>
                <FormField label="Last model year" errorText={errors.yearMax}>
                  <Input value={yearMax} inputMode="numeric" onChange={({ detail }) => setYearMax(detail.value)} />
                </FormField>
              </SpaceBetween>
            </SpaceBetween>
          )}
          <FormField label="Start date (UTC)" errorText={errors.startDate}>
            <Input value={startDate} onChange={({ detail }) => setStartDate(detail.value)} placeholder="YYYY-MM-DD" />
          </FormField>
        </SpaceBetween>
      </Form>
    </Container>
  );
};

export default PmScheduleForm;
