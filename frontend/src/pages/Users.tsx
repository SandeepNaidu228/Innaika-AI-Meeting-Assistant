import { useEffect, useState } from 'react';
import { usersApi } from '../api';
import type { User, UserRole } from '../types';
import { usePendingAction, usePendingMap } from '../hooks/usePending';

const Icons = {
  user: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" />
      <circle cx="12" cy="7" r="4" />
    </svg>
  ),
  plus: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M5 12h14" />
      <path d="M12 5v14" />
    </svg>
  ),
  edit: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z" />
    </svg>
  ),
  trash: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 6h18" />
      <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
      <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
    </svg>
  ),
  save: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z" />
      <path d="M17 21v-8H7v8" />
      <path d="M7 3v5h8" />
    </svg>
  ),
  cancel: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M18 6 6 18" />
      <path d="m6 6 12 12" />
    </svg>
  ),
};

function roleBadge(role: UserRole): { cls: string; label: string } {
  switch (role) {
    case 'ADMIN': return { cls: 'summary-badge--red', label: 'Admin' };
    case 'MANAGER': return { cls: 'summary-badge--amber', label: 'Manager' };
    case 'MEMBER': return { cls: 'summary-badge--blue', label: 'Member' };
  }
}

export function Users() {
  const [users, setUsers] = useState<User[]>([]);
  const [total, setTotal] = useState(0);
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [role, setRole] = useState<UserRole>('MEMBER');
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editName, setEditName] = useState('');
  const [editEmail, setEditEmail] = useState('');
  const [editRole, setEditRole] = useState<UserRole>('MEMBER');
  const [error, setError] = useState<string | null>(null);
  // Independent pending states per action: adding a user, saving an edit and
  // deleting a row each guard only their own request — one pending action
  // never blocks the other buttons.
  const addAction = usePendingAction();
  const saveAction = usePendingAction();
  const deleteMap = usePendingMap();

  useEffect(() => {
    refresh();
  }, []);

  async function refresh() {
    setError(null);
    try {
      const data = await usersApi.list({ limit: 100 });
      setUsers(data.items);
      setTotal(data.total);
    } catch (e: any) {
      setError(e.message ?? 'Failed to load users');
    }
  }

  async function add(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim() || !email.trim()) return;
    setError(null);
    await addAction.run(async () => {
      try {
        await usersApi.create({ name: name.trim(), email: email.trim(), role });
        setName('');
        setEmail('');
        setRole('MEMBER');
        await refresh();
      } catch (e: any) {
        setError(e.message ?? 'Failed to create user');
      }
    });
  }

  function startEdit(u: User) {
    setEditingId(u.id);
    setEditName(u.name);
    setEditEmail(u.email);
    setEditRole(u.role);
  }

  function cancelEdit() {
    setEditingId(null);
  }

  async function saveEdit() {
    if (!editingId) return;
    setError(null);
    await saveAction.run(async () => {
      try {
        await usersApi.update(editingId, {
          name: editName.trim() || undefined,
          email: editEmail.trim() || undefined,
          role: editRole,
        });
        setEditingId(null);
        await refresh();
      } catch (e: any) {
        setError(e.message ?? 'Failed to update user');
      }
    });
  }

  async function remove(id: string) {
    setError(null);
    await deleteMap.run(id, async () => {
      if (!confirm('Delete this user?')) return;
      try {
        await usersApi.remove(id);
        await refresh();
      } catch (e: any) {
        setError(e.message ?? 'Failed to delete user');
      }
    });
  }

  return (
    <div className="fade-in-up">
      <div className="page-header">
        <div>
          <h1 className="page-header__title">Users</h1>
          <p className="page-header__subtitle">
            Manage team members and their roles — action items are assigned to
            matching users automatically.
          </p>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {/* Add user form */}
      <div className="card">
        <h3 style={{ marginBottom: 16 }}>Add a user</h3>
        <form onSubmit={add} className="row wrap" style={{ gap: 12 }}>
          <div style={{ flex: 1, minWidth: 180 }}>
            <label className="form-label" htmlFor="user-name">Name</label>
            <input
              id="user-name"
              className="input"
              placeholder="Name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              required
            />
          </div>
          <div style={{ flex: 1, minWidth: 220 }}>
            <label className="form-label" htmlFor="user-email">Email</label>
            <input
              id="user-email"
              className="input"
              placeholder="Email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
            />
          </div>
          <div style={{ width: 160 }}>
            <label className="form-label" htmlFor="user-role">Role</label>
            <select
              id="user-role"
              className="input"
              value={role}
              onChange={(e) => setRole(e.target.value as UserRole)}
            >
              <option value="MEMBER">Member</option>
              <option value="MANAGER">Manager</option>
              <option value="ADMIN">Admin</option>
            </select>
          </div>
          <div style={{ alignSelf: 'flex-end' }}>
            <button
              className="btn"
              type="submit"
              disabled={addAction.pending || !name.trim() || !email.trim()}
              aria-busy={addAction.pending || undefined}
            >
              {addAction.pending && (
                <span className="spinner btn-spinner" aria-hidden="true" />
              )}
              {addAction.pending ? 'Adding…' : Icons.plus}
              {!addAction.pending && 'Add'}
            </button>
          </div>
        </form>
      </div>

      {/* Users table */}
      <div className="card" style={{ padding: 0, overflow: 'hidden' }}>
        <div style={{ padding: '20px 24px', borderBottom: '1px solid var(--border)' }}>
          <h3 style={{ margin: 0 }}>All users ({total})</h3>
        </div>
        {users.length === 0 ? (
          <div className="empty-state" style={{ border: 'none' }}>
            <div className="empty-state__icon">{Icons.user}</div>
            <div className="empty-state__title">No users yet</div>
            <p className="empty-state__text">Add a user above to get started.</p>
          </div>
        ) : (
          <div className="table-container" style={{ border: 'none', borderRadius: 0 }}>
            <table className="data">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Email</th>
                  <th>Role</th>
                  <th>Created</th>
                  <th style={{ width: 160 }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {users.map((u) => {
                  const badge = roleBadge(u.role);
                  return (
                    <tr key={u.id}>
                      {editingId === u.id ? (
                        <>
                          <td>
                            <input
                              className="input"
                              value={editName}
                              onChange={(e) => setEditName(e.target.value)}
                              aria-label="Edit name"
                            />
                          </td>
                          <td>
                            <input
                              className="input"
                              value={editEmail}
                              onChange={(e) => setEditEmail(e.target.value)}
                              aria-label="Edit email"
                            />
                          </td>
                          <td>
                            <select
                              className="input"
                              value={editRole}
                              onChange={(e) => setEditRole(e.target.value as UserRole)}
                              aria-label="Edit role"
                            >
                              <option value="MEMBER">Member</option>
                              <option value="MANAGER">Manager</option>
                              <option value="ADMIN">Admin</option>
                            </select>
                          </td>
                          <td className="muted">
                            {new Date(u.created_at).toLocaleString()}
                          </td>
                          <td>
                            <div className="row" style={{ gap: 6 }}>
                              <button
                                className="btn btn--sm"
                                onClick={saveEdit}
                                disabled={saveAction.pending}
                                aria-busy={saveAction.pending || undefined}
                              >
                                {saveAction.pending && (
                                  <span className="spinner btn-spinner" aria-hidden="true" />
                                )}
                                {saveAction.pending ? 'Saving…' : Icons.save}
                                {!saveAction.pending && 'Save'}
                              </button>
                              <button className="btn btn--sm btn--secondary" onClick={cancelEdit}>
                                {Icons.cancel}
                                Cancel
                              </button>
                            </div>
                          </td>
                        </>
                      ) : (
                        <>
                          <td>
                            <div className="row" style={{ gap: 10 }}>
                              <div className="navbar__avatar" style={{ width: 28, height: 28, fontSize: 11 }}>
                                {u.name.slice(0, 2).toUpperCase()}
                              </div>
                              <span style={{ fontWeight: 500 }}>{u.name}</span>
                            </div>
                          </td>
                          <td>{u.email}</td>
                          <td>
                            <span className={`summary-badge ${badge.cls}`}>{badge.label}</span>
                          </td>
                          <td className="muted">
                            {new Date(u.created_at).toLocaleString()}
                          </td>
                          <td>
                            <div className="row" style={{ gap: 6 }}>
                              <button
                                className="btn btn--sm btn--secondary"
                                onClick={() => startEdit(u)}
                                disabled={u.id === editingId && saveAction.pending}
                              >
                                {Icons.edit}
                                Edit
                              </button>
                              <button
                                className="btn btn--sm btn--danger"
                                onClick={() => remove(u.id)}
                                disabled={deleteMap.isPending(u.id)}
                                aria-busy={deleteMap.isPending(u.id) || undefined}
                              >
                                {deleteMap.isPending(u.id) && (
                                  <span className="spinner btn-spinner" aria-hidden="true" />
                                )}
                                {deleteMap.isPending(u.id) ? 'Deleting…' : Icons.trash}
                                {!deleteMap.isPending(u.id) && 'Delete'}
                              </button>
                            </div>
                          </td>
                        </>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}