import React, { useState, useEffect, useCallback } from 'react';
import {
  Table, Button, SpaceBetween, Header, Modal, FormField, Input, Select, Box,
  StatusIndicator, Badge, ButtonDropdown, Alert, Multiselect
} from '@cloudscape-design/components';
import { useAuth } from '../../auth/useAuth';
import { getRuntimeConfig } from '../../config/api';

interface User {
  username: string;
  email: string;
  status: string;
  enabled: boolean;
  groups: string[];
  fleetIds: string;
  vehicleIds: string;
  createdAt: string;
}

const ROLE_OPTIONS = [
  { label: 'Platform Admin', value: 'platform-admin' },
  { label: 'Fleet Operator', value: 'fleet-operator' },
  { label: 'Fleet Viewer', value: 'fleet-viewer' },
  { label: 'Connect Agent', value: 'connect-agent' },
  { label: 'Product Engineer', value: 'product-engineer' },
  // Scoped read-only (link-code guests). Listed so an edit shows and keeps it (review g7a c5 W1).
  { label: 'Fleet Guest', value: 'fleet-guest' },
];

/**
 * The user's CMS role: the first ROLE_OPTIONS value (in that order) the user holds, or null. A user's groups also
 * carry other portals' groups (connected-services, OTA, DMS) in an undocumented order, and main_api assigns only
 * CMS roles (issues/2026-12-13-main-api-user-routes-grant-any-group), so the edit form and badge must not use
 * the user's first group.
 */
export function cmsRoleOf(groups: readonly string[]): string | null {
  const found = ROLE_OPTIONS.find((o) => groups.includes(o.value));
  return found ? found.value : null;
}

/**
 * A blank create/edit form. Create opens with it, so a value left by "Edit Role & Fleets" (an empty role for a user
 * with no CMS role, another user's fleets) never reaches a new user (review g7a c6 W1).
 */
export function blankUserForm() {
  return { email: '', group: 'fleet-operator', fleetIds: '', vehicleIds: '', tempPassword: '' };
}

/**
 * The PUT body for "Edit Role & Fleets": `group` only when the operator picked a different CMS role than the user
 * had, so a fleets-only edit never changes the role (review g7a c5 W1: a guest or a user with no CMS role must not
 * be moved to the unscoped fleet-viewer by a Save).
 */
export function editUpdateBody(originalGroup: string | null, formGroup: string, fleetIds: string):
  { action: 'update'; fleetIds: string; group?: string } {
  const body: { action: 'update'; fleetIds: string; group?: string } = { action: 'update', fleetIds };
  if (formGroup && formGroup !== originalGroup) body.group = formGroup;
  return body;
}

export default function UserManagement() {
  const { getIdToken } = useAuth();
  const [users, setUsers] = useState<User[]>([]);
  const [fleets, setFleets] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [showCreate, setShowCreate] = useState(false);
  const [showEdit, setShowEdit] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [selectedUser, setSelectedUser] = useState<User | null>(null);
  const [editOriginalGroup, setEditOriginalGroup] = useState<string | null>(null);
  const [alert, setAlert] = useState<{ type: 'success' | 'error'; msg: string } | null>(null);
  const [form, setForm] = useState(blankUserForm());
  const [passwordForm, setPasswordForm] = useState({ tempPassword: '' });

  const apiBase = (window as any).runtimeConfig?.apiEndpoint || getRuntimeConfig().apiEndpoint || '';

  const hdrs = useCallback(() => {
    const token = getIdToken() || sessionStorage.getItem('idToken') || localStorage.getItem('idToken');
    return { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) };
  }, [getIdToken]);

  const fetchUsers = useCallback(async () => {
    setLoading(true);
    try {
      const resp = await fetch(`${apiBase}api/v1/users`, { headers: hdrs() });
      const data = await resp.json();
      setUsers(data.users || []);
    } catch (e) { console.error(e); }
    setLoading(false);
  }, [apiBase, hdrs]);

  const fetchFleets = useCallback(async () => {
    try {
      const resp = await fetch(`${apiBase}api/v1/fleets`, { headers: hdrs() });
      const data = await resp.json();
      setFleets(data.fleets || []);
    } catch (e) { console.error(e); }
  }, [apiBase, hdrs]);

  useEffect(() => { fetchUsers(); fetchFleets(); }, []);

  const doAction = async (username: string, action: string, extra: Record<string, any> = {}) => {
    try {
      const resp = await fetch(`${apiBase}api/v1/users/${encodeURIComponent(username)}`, {
        method: 'PUT', headers: hdrs(),
        body: JSON.stringify({ action, ...extra }),
      });
      const data = await resp.json();
      if (resp.ok) {
        setAlert({ type: 'success', msg: data.message });
        fetchUsers();
      } else {
        setAlert({ type: 'error', msg: data.error });
      }
    } catch (e: any) { setAlert({ type: 'error', msg: e.message }); }
  };

  const createUser = async () => {
    try {
      const resp = await fetch(`${apiBase}api/v1/users`, {
        method: 'POST', headers: hdrs(), body: JSON.stringify(form),
      });
      const data = await resp.json();
      if (resp.ok) {
        setAlert({ type: 'success', msg: `User ${form.email} created` });
        setShowCreate(false);
        setForm(blankUserForm());
        fetchUsers();
      } else { setAlert({ type: 'error', msg: data.error }); }
    } catch (e: any) { setAlert({ type: 'error', msg: e.message }); }
  };

  const updateUser = async () => {
    if (!selectedUser) return;
    const { action, ...extra } = editUpdateBody(editOriginalGroup, form.group, form.fleetIds);
    await doAction(selectedUser.username, action, extra);
    setShowEdit(false);
  };

  const deleteUser = async (username: string) => {
    if (!confirm(`Delete user ${username}? This cannot be undone.`)) return;
    try {
      await fetch(`${apiBase}api/v1/users/${encodeURIComponent(username)}`, { method: 'DELETE', headers: hdrs() });
      setAlert({ type: 'success', msg: `User ${username} deleted` });
      fetchUsers();
    } catch (e: any) { setAlert({ type: 'error', msg: e.message }); }
  };

  const fleetOptions = fleets.map(f => ({ label: `${f.name || f.fleetId} (${f.fleetId})`, value: f.fleetId }));

  return (
    <SpaceBetween size="l">
      {alert && <Alert type={alert.type} dismissible onDismiss={() => setAlert(null)}>{alert.msg}</Alert>}

      <Table
        header={
          <Header variant="h2" counter={`(${users.length})`}
            actions={<Button variant="primary" onClick={() => { setForm(blankUserForm()); setShowCreate(true); }}>Create User</Button>}>
            User Management
          </Header>
        }
        loading={loading}
        items={users}
        columnDefinitions={[
          { id: 'email', header: 'Email', cell: (u) => u.email, sortingField: 'email' },
          { id: 'status', header: 'Status', cell: (u) => {
            if (!u.enabled) return <StatusIndicator type="stopped">Disabled</StatusIndicator>;
            if (u.status === 'CONFIRMED') return <StatusIndicator type="success">Active</StatusIndicator>;
            if (u.status === 'FORCE_CHANGE_PASSWORD') return <StatusIndicator type="warning">Pending</StatusIndicator>;
            return <StatusIndicator type="info">{u.status}</StatusIndicator>;
          }},
          { id: 'role', header: 'Role', cell: (u) => (
            <Badge color={u.groups.includes('platform-admin') ? 'red' : u.groups.includes('fleet-operator') ? 'blue' : 'grey'}>
              {cmsRoleOf(u.groups) || 'none'}
            </Badge>
          )},
          { id: 'fleetIds', header: 'Fleet IDs', cell: (u) => u.fleetIds || '—' },
          { id: 'actions', header: 'Actions', cell: (u) => (
            <ButtonDropdown
              variant="icon"
              ariaLabel="User actions"
              expandToViewport={true}
              items={[
                { id: 'edit', text: 'Edit Role & Fleets' },
                { id: 'setPassword', text: 'Set Temporary Password' },
                { id: 'resetPassword', text: 'Send Password Reset' },
                { id: 'resendInvite', text: 'Resend Invite Email', disabled: u.status !== 'FORCE_CHANGE_PASSWORD' },
                { id: u.enabled ? 'disable' : 'enable', text: u.enabled ? 'Disable User' : 'Enable User' },
                { id: 'delete', text: 'Delete User' },
              ]}
              onItemClick={({ detail }) => {
                switch (detail.id) {
                  case 'edit':
                    setSelectedUser(u);
                    setEditOriginalGroup(cmsRoleOf(u.groups));
                    setForm({ ...form, group: cmsRoleOf(u.groups) ?? '', fleetIds: u.fleetIds });
                    setShowEdit(true);
                    break;
                  case 'setPassword':
                    setSelectedUser(u);
                    setPasswordForm({ tempPassword: '' });
                    setShowPassword(true);
                    break;
                  case 'resetPassword': doAction(u.username, 'resetPassword'); break;
                  case 'resendInvite': doAction(u.username, 'resendInvite'); break;
                  case 'disable': doAction(u.username, 'disable'); break;
                  case 'enable': doAction(u.username, 'enable'); break;
                  case 'delete': deleteUser(u.username); break;
                }
              }}
            />
          )},
        ]}
        empty={<Box textAlign="center">No users found. Create one to get started.</Box>}
        sortingDisabled={false}
      />

      {/* Create User Modal */}
      <Modal visible={showCreate} onDismiss={() => setShowCreate(false)} header="Create User" size="medium"
        footer={<SpaceBetween direction="horizontal" size="xs"><Button onClick={() => setShowCreate(false)}>Cancel</Button><Button variant="primary" onClick={createUser}>Create</Button></SpaceBetween>}>
        <SpaceBetween size="m">
          <FormField label="Email" constraintText="User will receive an invite email">
            <Input value={form.email} onChange={({ detail }) => setForm({ ...form, email: detail.value })} placeholder="user@example.com" />
          </FormField>
          <FormField label="Role">
            <Select selectedOption={ROLE_OPTIONS.find(o => o.value === form.group) || ROLE_OPTIONS[1]} options={ROLE_OPTIONS}
              onChange={({ detail }) => setForm({ ...form, group: detail.selectedOption.value || 'fleet-operator' })} />
          </FormField>
          <FormField label="Fleet Assignment" description="Select fleets this user can access">
            <Multiselect
              selectedOptions={form.fleetIds ? form.fleetIds.split(',').map(id => fleetOptions.find(o => o.value === id.trim()) || { label: id.trim(), value: id.trim() }) : []}
              options={fleetOptions}
              onChange={({ detail }) => setForm({ ...form, fleetIds: detail.selectedOptions.map(o => o.value).join(',') })}
              placeholder="Select fleets"
            />
          </FormField>
          <FormField label="Temporary Password" constraintText="Min 8 chars, uppercase, lowercase, number, symbol">
            <Input type="password" value={form.tempPassword} onChange={({ detail }) => setForm({ ...form, tempPassword: detail.value })} />
          </FormField>
        </SpaceBetween>
      </Modal>

      {/* Edit User Modal */}
      <Modal visible={showEdit} onDismiss={() => setShowEdit(false)} header={`Edit ${selectedUser?.email}`} size="medium"
        footer={<SpaceBetween direction="horizontal" size="xs"><Button onClick={() => setShowEdit(false)}>Cancel</Button><Button variant="primary" onClick={updateUser}>Save</Button></SpaceBetween>}>
        <SpaceBetween size="m">
          <FormField label="Role">
            <Select selectedOption={ROLE_OPTIONS.find(o => o.value === form.group) ?? null} options={ROLE_OPTIONS}
              placeholder="No CMS role (unchanged)"
              onChange={({ detail }) => setForm({ ...form, group: detail.selectedOption.value || '' })} />
          </FormField>
          <FormField label="Fleet Assignment">
            <Multiselect
              selectedOptions={form.fleetIds ? form.fleetIds.split(',').map(id => fleetOptions.find(o => o.value === id.trim()) || { label: id.trim(), value: id.trim() }) : []}
              options={fleetOptions}
              onChange={({ detail }) => setForm({ ...form, fleetIds: detail.selectedOptions.map(o => o.value).join(',') })}
              placeholder="Select fleets"
            />
          </FormField>
        </SpaceBetween>
      </Modal>

      {/* Set Password Modal */}
      <Modal visible={showPassword} onDismiss={() => setShowPassword(false)} header={`Set Password for ${selectedUser?.email}`}
        footer={<SpaceBetween direction="horizontal" size="xs"><Button onClick={() => setShowPassword(false)}>Cancel</Button>
          <Button variant="primary" onClick={() => { doAction(selectedUser!.username, 'setTempPassword', { tempPassword: passwordForm.tempPassword }); setShowPassword(false); }}>Set Password</Button></SpaceBetween>}>
        <FormField label="Temporary Password" constraintText="User will be required to change on next login">
          <Input type="password" value={passwordForm.tempPassword} onChange={({ detail }) => setPasswordForm({ tempPassword: detail.value })} />
        </FormField>
      </Modal>
    </SpaceBetween>
  );
}
