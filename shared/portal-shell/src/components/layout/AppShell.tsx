// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AppShell: the layout frame from the CS portal (sticky top bar, side navigation, page header,
 * content block), without the CS screens or registry. Everything portal-specific is a prop.
 *
 * The top bar is `<header id="h">` and must stay sticky, not fixed; `AppShell.css` sets that
 * and AppLayout reads it through `headerSelector="#h"`. The routed screen sits in one plain
 * `<div className="cs-page-body">` block so header overlap rules have a stable target.
 */

import AppLayout, { type AppLayoutProps } from "@cloudscape-design/components/app-layout";
import SideNavigation, { type SideNavigationProps } from "@cloudscape-design/components/side-navigation";
import TopNavigation from "@cloudscape-design/components/top-navigation";
import React, { useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import "./AppShell.css";
import { getRuntimeConfig } from "../../auth/config";
import { clearAuthStorage, getSession, signOut, type TokenStorage } from "../../auth/session";
import PageHeader, { type PageHeaderProps } from "../commons/PageHeader";

export type PageChrome = Pick<PageHeaderProps, "title" | "description" | "breadcrumbs">;

export interface AppShellProps {
  children: React.ReactNode;
  /** Portal name in the top bar and the nav header. */
  title: string;
  /** Default `/`. */
  homeHref?: string;
  navItems: SideNavigationProps.Item[];
  /** Page title, description and breadcrumbs for a path. `null` renders no page header. */
  pageChrome?: (pathname: string) => PageChrome | null;
  /** AppLayout content type for a path. Default `"default"`. */
  contentType?: (pathname: string) => AppLayoutProps.ContentType;
  /** Rendered in the top bar's search slot, for example a find-vehicle box. */
  search?: React.ReactNode;
  /** Sign-out. Default: clear tokens and go to the Hosted UI logout. */
  onSignOut?: () => void;
  tokenStorage?: TokenStorage;
}

function defaultSignOut(): void {
  try {
    signOut(getRuntimeConfig());
  } catch {
    // No runtime config: still clear every token, then go home.
    clearAuthStorage();
    window.location.assign("/");
  }
}

const AppShell: React.FC<AppShellProps> = ({
  children,
  title,
  homeHref = "/",
  navItems,
  pageChrome,
  contentType,
  search,
  onSignOut = defaultSignOut,
  tokenStorage,
}) => {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const [navigationOpen, setNavigationOpen] = useState(true);
  const chrome = pageChrome ? pageChrome(pathname) : null;

  return (
    <>
      <header id="h" data-testid="app-top-bar">
        <TopNavigation
          identity={{
            title,
            href: homeHref,
            onFollow: (e) => {
              e.preventDefault();
              void navigate(homeHref);
            },
          }}
          search={search}
          utilities={[
            {
              type: "menu-dropdown",
              text: getSession({ tokenStorage })?.alias ?? "Account",
              iconName: "user-profile",
              ariaLabel: "Account and sign out",
              items: [{ id: "signout", text: "Sign out", ariaLabel: "Sign out", iconName: "lock-private" }],
              onItemClick: ({ detail }) => {
                if (detail.id === "signout") onSignOut();
              },
            },
          ]}
          i18nStrings={{ overflowMenuTriggerText: "More", overflowMenuTitleText: "All" }}
        />
      </header>

      <AppLayout
        data-testid="app-layout"
        headerSelector="#h"
        navigationWidth={280}
        toolsHide
        contentType={contentType ? contentType(pathname) : "default"}
        navigationOpen={navigationOpen}
        onNavigationChange={({ detail }) => setNavigationOpen(detail.open)}
        navigation={
          <SideNavigation
            data-testid="side-navigation"
            header={{ text: title, href: homeHref }}
            activeHref={pathname}
            items={navItems}
            onFollow={(e) => {
              e.preventDefault();
              void navigate(e.detail.href);
            }}
          />
        }
        content={
          <main data-testid="app-main-content">
            {chrome && (
              <PageHeader
                title={chrome.title}
                description={chrome.description}
                breadcrumbs={chrome.breadcrumbs}
                onBreadcrumbFollow={(e) => {
                  e.preventDefault();
                  void navigate(e.detail.href);
                }}
              />
            )}
            <div className="cs-page-body">{children}</div>
          </main>
        }
      />
    </>
  );
};

export default AppShell;
