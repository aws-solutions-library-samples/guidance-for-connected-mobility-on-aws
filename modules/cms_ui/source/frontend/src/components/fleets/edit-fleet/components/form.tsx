// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState, useContext, useEffect } from "react";
import useLocationHash from "../../fleet-management/use-location-hash";
import { ApiContext } from "@/api/provider";
import {
  Alert,
  Button,
  Form,
  SpaceBetween,
} from "@cloudscape-design/components";
import { CreateFleetInputPanel } from "./input-panel";
import { getRuntimeConfig } from "../../../../config/api";

// Simple interface to replace EditFleetEntry
interface EditFleetEntry {
  name?: string;
  description?: string;
  operationalCity?: string;
  [key: string]: any;
}

import { UI_ROUTES } from "@/utils/constants";
import { Modal, Box } from "@cloudscape-design/components";
import { useNavigate } from "react-router-dom";
import { authFetch } from '../../../../utils/authFetch';

interface BaseFormProps {
  content: React.ReactElement;
  onCancelClick: any;
  onSubmitClick: any;
  header: React.ReactElement;
}

// Both buttons act through onClick only (formAction="none"). Cancel used to be a default submit
// button, so clicking it also fired a native submit (onSubmit(undefined), which threw), and Enter in
// a field clicked Cancel and discarded the edit. Enter now does nothing; the primary button's own
// handler always prevented its native submit (issue 2026-10-02-fi-dead-controls-and-overclaiming-copy).
function FormActions({ onCancelClick, onSubmitClick }: any) {
  return (
    <SpaceBetween direction="horizontal" size="xs">
      <Button variant="link" formAction="none" onClick={onCancelClick}>
        Cancel
      </Button>
      <Button data-testid="create" variant="primary" formAction="none" onClick={onSubmitClick}>
        Edit fleet
      </Button>
    </SpaceBetween>
  );
}

function BaseForm({
  content,
  onCancelClick,
  onSubmitClick,
  header,
}: BaseFormProps) {
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (onSubmitClick) {
          onSubmitClick(event);
        }
      }}
    >
      <Form
        header={header}
        actions={
          <FormActions
            onCancelClick={onCancelClick}
            onSubmitClick={onSubmitClick}
          />
        }
        errorIconAriaLabel="Error"
      >
        {content}
      </Form>
    </form>
  );
}

// No tags: main_api's PUT /api/v1/fleets/{id} saves only name, description and status, so a Tags
// panel here edited nothing (issue 2026-10-02-placeholder-pages-and-edit-fleet-load).
const defaultData: EditFleetEntry = {
  id: "",
  name: "",
  description: "",
};

/** Why the fleet couldn't be loaded for editing, from the GET's status. */
export function loadFailureReason(status: number): string {
  if (status === 403) return "Your account can't view this fleet.";
  if (status === 404) return "This fleet doesn't exist.";
  return "Couldn't load this fleet.";
}

export function FormFull({ loadHelpPanelContent, header }: any) {
  const [data, _setData] = useState<EditFleetEntry>(defaultData);
  const setData = (updateObj = {}) =>
    _setData((prevData) => ({ ...prevData, ...updateObj }));

  const api = useContext(ApiContext);

  const locationHash = useLocationHash();

  const navigate = useNavigate();

  // Starts true so the empty form never shows before the fleet has loaded.
  const [loading, setLoading] = useState(true);
  // Set when the fleet couldn't be loaded: the form is not shown, so nothing can be saved over it.
  const [loadError, setLoadError] = useState<string | null>(null);
  const [modalVisible, setModalVisible] = useState(false);
  const [modalConfig, setModalConfig] = useState<{
    title: string;
    message: string;
    type: "success" | "error";
  }>({
    title: "",
    message: "",
    type: "success",
  });

  const showModal = (
    type: "success" | "error",
    title: string,
    message: string,
  ) => {
    setModalConfig({
      type,
      title,
      message,
    });
    setModalVisible(true);
  };

  const handleModalDismiss = () => {
    setModalVisible(false);

    // If it was a successful submission, we might want to perform additional actions
    if (modalConfig.type === "success") {
      navigate(UI_ROUTES.FLEET_MANAGEMENT);
    }
  };

  useEffect(() => {
    async function setFleet() {
      if (!locationHash || locationHash === 'undefined' || locationHash.trim() === '') {
        setLoadError("No fleet was selected. Open Edit Fleet from a fleet on the Fleets page.");
        setLoading(false);
        return;
      }

      try {
        setLoading(true);
        setLoadError(null);
        const response = await authFetch(`${getRuntimeConfig().apiEndpoint}api/v1/fleets/${encodeURIComponent(locationHash)}`);
        if (!response.ok) {
          setLoadError(loadFailureReason(response.status));
          return;
        }
        // main_api answers {fleet: {...}}. The form used to read the top level, so the name and
        // description loaded empty (a save would have sent them back empty, had saves not failed).
        const body = await response.json();
        const fleet = body?.fleet;
        if (!fleet || typeof fleet !== "object") {
          setLoadError(loadFailureReason(0));
          return;
        }
        const name = typeof fleet.name === "string" ? fleet.name : typeof fleet.fleetName === "string" ? fleet.fleetName : "";
        setData({
          id: locationHash,
          name,
          description: typeof fleet.description === "string" ? fleet.description : "",
          // Sent back unchanged. main_api's PUT always declares #status, and DynamoDB rejects a
          // declared name the update doesn't use, so a save without status failed with a 500 and
          // no fleet was ever edited (issue 2026-10-02-placeholder-pages-and-edit-fleet-load).
          ...(typeof fleet.status === "string" ? { status: fleet.status } : {}),
        });
      } catch (error) {
        console.error('Error loading fleet for editing:', error);
        setLoadError(loadFailureReason(0));
      } finally {
        setLoading(false);
      }
    }

    setFleet();
  }, [locationHash]);

  const editFleet = async () => {
    if (!locationHash || locationHash === 'undefined' || locationHash.trim() === '') {
      console.warn('Cannot edit fleet: locationHash is undefined or empty:', locationHash);
      showModal(
        "error",
        "Error",
        "Invalid fleet identifier. Please navigate to a valid fleet.",
      );
      return;
    }
    
    try {
      const response = await authFetch(`${getRuntimeConfig().apiEndpoint}api/v1/fleets/${encodeURIComponent(locationHash)}`, {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({ id: locationHash, entry: data })
      });

      if (response.ok) {
        showModal("success", "Success!", "Fleet edited successfully.");
        // Reset form
        setData(defaultData);
      } else {
        showModal(
          "error",
          "Failed",
          // main_api lets only platform admins update fleets.
          response.status === 403
            ? "Only platform admins can edit fleets."
            : "There was an error editing the fleet. Please try again.",
        );
      }
    } catch (error) {
      showModal(
        "error",
        "Error",
        "An unexpected error occurred. Please try again later.",
      );
      console.error("Submit error:", error);
    } finally {
      setLoading(false);
    }
  };

  const onSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    setLoading(true);
    await editFleet();
  };

  if (loading) {
    return (
      <div>
        <Box textAlign="center" color="inherit">
          <p>Loading ...</p>
        </Box>
      </div>
    );
  }

  if (loadError) {
    return (
      <SpaceBetween size="m">
        <Alert type="error" header="Can't edit this fleet">
          {loadError}
        </Alert>
        <Button variant="link" onClick={() => navigate(UI_ROUTES.FLEET_MANAGEMENT)}>
          Back to Fleets
        </Button>
      </SpaceBetween>
    );
  }

  return (
    <div>
      <BaseForm
        header={header}
        content={
          <SpaceBetween size="l">
            <CreateFleetInputPanel
              loadHelpPanelContent={loadHelpPanelContent}
              inputData={data}
              setInputData={setData}
            />
          </SpaceBetween>
        }
        onCancelClick={() => {
          setData(defaultData);
          navigate(UI_ROUTES.FLEET_MANAGEMENT);
        }}
        onSubmitClick={onSubmit}
      />
      <Modal
        visible={modalVisible}
        onDismiss={handleModalDismiss}
        header={modalConfig.title}
        closeAriaLabel="Close modal"
      >
        <Box
          color={
            modalConfig.type === "success"
              ? "text-status-success"
              : "text-status-error"
          }
        >
          <SpaceBetween size="m">
            <Box>{modalConfig.message}</Box>
            <Button onClick={handleModalDismiss} variant="primary">
              {modalConfig.type === "success" ? "Continue" : "Close"}
            </Button>
          </SpaceBetween>
        </Box>
      </Modal>
    </div>
  );
}
