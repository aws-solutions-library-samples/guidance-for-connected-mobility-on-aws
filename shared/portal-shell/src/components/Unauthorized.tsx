// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** Explicit "no access" screen. Never renders empty. */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import React from "react";

export interface UnauthorizedProps {
  /** Alert header, for example "Unauthorized: <portal name>". */
  header?: string;
  /** Body text, for example which groups grant access. */
  detail?: string;
}

const Unauthorized: React.FC<UnauthorizedProps> = ({
  header = "Unauthorized",
  detail = "Your account does not have access to this portal. Contact your administrator.",
}) => (
  <Box padding="xxl" data-testid="unauthorized-view">
    <Alert type="error" header={header} data-testid="unauthorized-alert">
      {detail}
    </Alert>
  </Box>
);

export default Unauthorized;
