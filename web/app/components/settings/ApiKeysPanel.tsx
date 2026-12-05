import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiKeysApi, auditApi } from "../../lib/api";
import type { ApiKey, ApiKeyCreated, ApiKeyScope, AuditEntry } from "../../types/models";

const EXPIRY_OPTIONS: { label: string; days: number | null }[] = [
  { label: "30 days", days: 30 },
  { label: "90 days", days: 90 },
  { label: "1 year", days: 365 },
  { label: "Never", days: null },
];
const DEFAULT_EXPIRY_DAYS = 90;

function formatDate(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

function keyStatus(key: ApiKey): { label: string; className: string } {
  if (key.revoked_at) return { label: "Revoked", className: "text-red-400" };
  if (key.expires_at && new Date(key.expires_at) <= new Date()) {
    return { label: "Expired", className: "text-yellow-400" };
  }
  return { label: "Active", className: "text-green-400" };
}

function actorLabel(entry: AuditEntry, keys: ApiKey[]): string {
  if (entry.actor_type === "session") return "You (browser)";
  const key = keys.find((k) => k.id === entry.api_key_id);
  return key ? `Key “${key.name}”` : `Key #${entry.api_key_id}`;
}

export function ApiKeysPanel() {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [allowWrite, setAllowWrite] = useState(false);
  const [expiresInDays, setExpiresInDays] = useState<number | null>(DEFAULT_EXPIRY_DAYS);
  const [created, setCreated] = useState<ApiKeyCreated | null>(null);
  const [copied, setCopied] = useState(false);

  const { data: keys = [] } = useQuery({ queryKey: ["api-keys"], queryFn: apiKeysApi.list });
  const { data: activity = [] } = useQuery({ queryKey: ["audit"], queryFn: () => auditApi.list(20) });

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["api-keys"] });
    queryClient.invalidateQueries({ queryKey: ["audit"] });
  };

  const createMutation = useMutation({
    mutationFn: apiKeysApi.create,
    onSuccess: (key) => {
      setCreated(key);
      setName("");
      setAllowWrite(false);
      setExpiresInDays(DEFAULT_EXPIRY_DAYS);
      refresh();
    },
    onError: (error: any) => alert(error.response?.data?.detail || "Could not create the key"),
  });

  const revokeMutation = useMutation({
    mutationFn: apiKeysApi.revoke,
    onSuccess: refresh,
    onError: (error: any) => alert(error.response?.data?.detail || "Could not revoke the key"),
  });

  const handleCreate = (event: React.FormEvent) => {
    event.preventDefault();
    const scopes: ApiKeyScope[] = allowWrite ? ["read", "write"] : ["read"];
    createMutation.mutate({ name: name.trim(), scopes, expires_in_days: expiresInDays });
  };

  const handleRevoke = (key: ApiKey) => {
    if (confirm(`Revoke “${key.name}”? Anything using it stops working immediately.`)) {
      revokeMutation.mutate(key.id);
    }
  };

  const copyKey = (value: string) => {
    navigator.clipboard.writeText(value);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  return (
    <>
      <div className="bg-gray-800 rounded-lg p-6 mb-6">
        <h2 className="text-xl font-semibold text-white">API Keys</h2>
        <p className="text-gray-400 text-sm mt-1 mb-4">
          Let scripts and agents read your data with{" "}
          <code className="text-gray-300">Authorization: Bearer &lt;key&gt;</code>. Keys with write
          access can add, edit and delete transactions and categories; every change is recorded in
          the activity log below. Keys can never create other keys or change your account.
        </p>

        {created && (
          <div className="mb-4 p-3 bg-gray-900 border border-green-700 rounded">
            <p className="text-green-300 text-sm mb-2">
              Copy your new key now. It will not be shown again.
            </p>
            <div className="flex gap-2">
              <code className="flex-1 px-3 py-2 bg-gray-950 border border-gray-700 rounded text-green-300 text-sm overflow-x-auto">
                {created.key}
              </code>
              <button
                onClick={() => copyKey(created.key)}
                className="px-3 py-2 bg-gray-700 hover:bg-gray-600 text-white rounded text-sm transition-colors"
              >
                {copied ? "Copied!" : "Copy"}
              </button>
              <button
                onClick={() => setCreated(null)}
                className="px-3 py-2 bg-gray-700 hover:bg-gray-600 text-white rounded text-sm transition-colors"
              >
                Done
              </button>
            </div>
          </div>
        )}

        <form onSubmit={handleCreate} className="flex flex-col gap-3 sm:flex-row sm:items-end mb-6">
          <div className="flex-1">
            <label className="block text-sm font-medium text-gray-400 mb-1">Name</label>
            <input
              type="text"
              value={name}
              maxLength={100}
              placeholder="e.g. my agent"
              onChange={(e) => setName(e.target.value)}
              className="w-full px-3 py-2 bg-gray-700 border border-gray-600 rounded text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-400 mb-1">Expires</label>
            <select
              value={expiresInDays ?? ""}
              onChange={(e) => setExpiresInDays(e.target.value ? Number(e.target.value) : null)}
              className="px-3 py-2 bg-gray-700 border border-gray-600 rounded text-white focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              {EXPIRY_OPTIONS.map((option) => (
                <option key={option.label} value={option.days ?? ""}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
          <label className="flex items-center gap-2 text-sm text-gray-300 sm:pb-2">
            <input type="checkbox" checked={allowWrite} onChange={(e) => setAllowWrite(e.target.checked)} />
            Allow writes
          </label>
          <button
            type="submit"
            disabled={!name.trim() || createMutation.isPending}
            className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded transition-colors disabled:bg-gray-600"
          >
            {createMutation.isPending ? "Creating..." : "Create key"}
          </button>
        </form>

        {keys.length === 0 ? (
          <p className="text-gray-500 text-sm">No keys yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm text-left">
              <thead className="text-gray-400">
                <tr>
                  <th className="py-2 pr-4 font-medium">Name</th>
                  <th className="py-2 pr-4 font-medium">Key</th>
                  <th className="py-2 pr-4 font-medium">Access</th>
                  <th className="py-2 pr-4 font-medium">Last used</th>
                  <th className="py-2 pr-4 font-medium">Status</th>
                  <th className="py-2"></th>
                </tr>
              </thead>
              <tbody className="text-gray-200">
                {keys.map((key) => {
                  const status = keyStatus(key);
                  return (
                    <tr key={key.id} className="border-t border-gray-700">
                      <td className="py-2 pr-4">{key.name}</td>
                      <td className="py-2 pr-4 font-mono text-gray-400">fin_{key.prefix}_…</td>
                      <td className="py-2 pr-4">{key.scopes.includes("write") ? "Read + write" : "Read"}</td>
                      <td className="py-2 pr-4">{formatDate(key.last_used_at)}</td>
                      <td className={`py-2 pr-4 ${status.className}`}>{status.label}</td>
                      <td className="py-2 text-right">
                        {!key.revoked_at && (
                          <button
                            onClick={() => handleRevoke(key)}
                            className="px-3 py-1 bg-red-700 hover:bg-red-600 text-white rounded transition-colors"
                          >
                            Revoke
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="bg-gray-800 rounded-lg p-6 mb-6">
        <h2 className="text-xl font-semibold text-white">Recent Activity</h2>
        <p className="text-gray-400 text-sm mt-1 mb-4">
          The last changes to your data, by you or by an API key. This log cannot be edited.
        </p>
        {activity.length === 0 ? (
          <p className="text-gray-500 text-sm">Nothing yet.</p>
        ) : (
          <ul className="divide-y divide-gray-700 text-sm">
            {activity.map((entry) => (
              <li key={entry.id} className="py-2 flex flex-col sm:flex-row sm:justify-between gap-1">
                <span className="text-gray-200">
                  <span className="font-mono text-blue-300">{entry.action}</span>
                  {entry.entity_id !== null && <span className="text-gray-400"> #{entry.entity_id}</span>}
                  <span className="text-gray-400"> · {actorLabel(entry, keys)}</span>
                </span>
                <span className="text-gray-500">{formatDate(entry.created_at)}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </>
  );
}
