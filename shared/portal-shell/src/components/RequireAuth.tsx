// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RequireAuth: fail-closed UI route guard.
 *
 * Decides what to render. Not an authorization boundary: the group check runs in the browser
 * against a token whose signature is not verified. Backend routes enforce their own check.
 *
 * - No valid session (absent, expired or malformed ID token): the sign-in screen.
 * - A session without any of `allowedGroups`: the unauthorized screen.
 * - A session whose `pathPolicy` refuses the path: the unauthorized screen, or a redirect
 *   when the policy returns one.
 * - Otherwise: children.
 *
 * While mounted, a timer fires just after the ID token's `exp` and re-renders, so a session
 * that expires while the user stays on one page shows the sign-in screen without waiting for
 * a navigation. The fleet console makes the same check with a 60 s timer.
 *
 * Never renders empty.
 */

import React, { useEffect, useState } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { getSession, isAuthorized, type Session, type TokenStorage } from "../auth/session";
import SignIn from "./SignIn";
import Unauthorized from "./Unauthorized";

/** `true` opens the path, `false` refuses it, `{ redirect }` sends the user elsewhere. */
export type PathDecision = boolean | { readonly redirect: string };

export interface RequireAuthProps {
  children: React.ReactNode;
  /** Groups that admit a session. An empty list admits nobody. */
  allowedGroups: readonly string[];
  /** Per-path rule for an authorized session. Absent: every path opens. */
  pathPolicy?: (session: Session, pathname: string) => PathDecision;
  /** Rendered with no valid session. Default: `<SignIn />`. */
  signIn?: React.ReactNode;
  /** Rendered when access is refused. Default: `<Unauthorized />`. */
  unauthorized?: React.ReactNode;
  tokenStorage?: TokenStorage;
}

/** `setTimeout` takes a signed 32-bit delay; a longer one fires at once. */
const MAX_TIMER_MS = 2_147_483_647;

const RequireAuth: React.FC<RequireAuthProps> = ({
  children,
  allowedGroups,
  pathPolicy,
  signIn,
  unauthorized,
  tokenStorage,
}) => {
  const session = getSession({ tokenStorage });
  const [, setTick] = useState(0);
  const exp = session?.exp;

  useEffect(() => {
    if (typeof exp !== "number") return undefined;
    // getSession treats the token as expired once exp < now in whole seconds.
    const delay = Math.min(Math.max((exp + 1) * 1000 - Date.now(), 0), MAX_TIMER_MS);
    const timer = setTimeout(() => setTick((t) => t + 1), delay);
    return () => clearTimeout(timer);
  });
  const { pathname } = useLocation();
  const refused = unauthorized ?? <Unauthorized />;

  if (session === null) return <>{signIn ?? <SignIn />}</>;
  if (!isAuthorized(session, allowedGroups)) return <>{refused}</>;

  if (pathPolicy) {
    const decision = pathPolicy(session, pathname);
    if (decision !== true) {
      if (typeof decision === "object" && decision !== null && decision.redirect !== pathname) {
        return <Navigate to={decision.redirect} replace />;
      }
      return <>{refused}</>;
    }
  }
  return <>{children}</>;
};

export default RequireAuth;
