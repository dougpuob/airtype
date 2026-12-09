// Passwordless sign-in with passkeys and FIDO2 security keys (WebAuthn).
// Uses navigator.credentials directly; the server (py_webauthn) builds the
// options and checks the answers.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest } from "./client";

export type PasskeyCredential = {
  id: string;
  label: string;
  rp_id: string;
  transports: string[];
  device_type: string;
  backed_up: boolean;
  created_at: string;
  last_used_at: string | null;
};

type Ceremony = { state: string; publicKey: Record<string, any> };

export function webauthnSupported(): boolean {
  return typeof window !== "undefined" && window.isSecureContext && "PublicKeyCredential" in window;
}

function fromB64url(value: string): ArrayBuffer {
  const base64 = value.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((value.length + 3) % 4);
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes.buffer;
}

function toB64url(value: ArrayBuffer | null | undefined): string | null {
  if (!value) return null;
  const bytes = new Uint8Array(value);
  let binary = "";
  for (let index = 0; index < bytes.length; index += 1) binary += String.fromCharCode(bytes[index]);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function descriptors(list: any[] | undefined) {
  return (list ?? []).map((item) => ({ ...item, id: fromB64url(item.id) }));
}

function creationOptions(options: Record<string, any>): PublicKeyCredentialCreationOptions {
  return {
    ...options,
    challenge: fromB64url(options.challenge),
    user: { ...options.user, id: fromB64url(options.user.id) },
    excludeCredentials: descriptors(options.excludeCredentials)
  } as PublicKeyCredentialCreationOptions;
}

function requestOptions(options: Record<string, any>): PublicKeyCredentialRequestOptions {
  return {
    ...options,
    challenge: fromB64url(options.challenge),
    allowCredentials: descriptors(options.allowCredentials)
  } as PublicKeyCredentialRequestOptions;
}

function friendlyError(error: unknown): Error {
  if (error instanceof DOMException) {
    if (error.name === "NotAllowedError") return new Error("Cancelled or timed out. Try again.");
    if (error.name === "InvalidStateError") return new Error("This key is already registered.");
    if (error.name === "SecurityError") return new Error("This address cannot use passkeys. Open AirType from its HTTPS address.");
  }
  return error instanceof Error ? error : new Error("Passkey request failed.");
}

async function createCredential(options: Record<string, any>) {
  let credential: PublicKeyCredential;
  try {
    credential = (await navigator.credentials.create({ publicKey: creationOptions(options) })) as PublicKeyCredential;
  } catch (error) {
    throw friendlyError(error);
  }
  const response = credential.response as AuthenticatorAttestationResponse;
  return {
    id: credential.id,
    rawId: toB64url(credential.rawId),
    type: credential.type,
    authenticatorAttachment: credential.authenticatorAttachment ?? undefined,
    response: {
      clientDataJSON: toB64url(response.clientDataJSON),
      attestationObject: toB64url(response.attestationObject),
      transports: typeof response.getTransports === "function" ? response.getTransports() : []
    },
    clientExtensionResults: credential.getClientExtensionResults()
  };
}

async function getCredential(options: Record<string, any>) {
  let credential: PublicKeyCredential;
  try {
    credential = (await navigator.credentials.get({ publicKey: requestOptions(options) })) as PublicKeyCredential;
  } catch (error) {
    throw friendlyError(error);
  }
  const response = credential.response as AuthenticatorAssertionResponse;
  return {
    id: credential.id,
    rawId: toB64url(credential.rawId),
    type: credential.type,
    authenticatorAttachment: credential.authenticatorAttachment ?? undefined,
    response: {
      clientDataJSON: toB64url(response.clientDataJSON),
      authenticatorData: toB64url(response.authenticatorData),
      signature: toB64url(response.signature),
      userHandle: toB64url(response.userHandle)
    },
    clientExtensionResults: credential.getClientExtensionResults()
  };
}

export async function signInWithPasskey() {
  const ceremony = await apiRequest<Ceremony>("/api/auth/webauthn/login/options", { method: "POST", body: "{}" });
  const credential = await getCredential(ceremony.publicKey);
  return apiRequest<Record<string, unknown>>("/api/auth/webauthn/login/verify", {
    method: "POST",
    body: JSON.stringify({ state: ceremony.state, credential })
  });
}

export async function registerPasskey(input: { label: string; setupCode?: string }) {
  const ceremony = await apiRequest<Ceremony>("/api/auth/webauthn/register/options", {
    method: "POST",
    body: JSON.stringify({ label: input.label, setup_code: input.setupCode ?? "" })
  });
  const credential = await createCredential(ceremony.publicKey);
  return apiRequest<{ registered: boolean; authenticated?: boolean; credential: PasskeyCredential }>(
    "/api/auth/webauthn/register/verify",
    { method: "POST", body: JSON.stringify({ state: ceremony.state, credential, label: input.label }) }
  );
}

export function usePasskeySignIn() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: signInWithPasskey,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["auth-status"] });
    }
  });
}

export function usePasskeyRegister() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: registerPasskey,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["auth-status"] });
      void queryClient.invalidateQueries({ queryKey: ["passkeys"] });
    }
  });
}

export function usePasskeysQuery(enabled: boolean) {
  return useQuery({
    queryKey: ["passkeys"],
    enabled,
    queryFn: () => apiRequest<{ credentials: PasskeyCredential[] }>("/api/auth/webauthn/credentials"),
    select: (data) => data.credentials
  });
}

export function useRenamePasskey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; label: string }) =>
      apiRequest(`/api/auth/webauthn/credentials/${encodeURIComponent(input.id)}`, {
        method: "PATCH",
        body: JSON.stringify({ label: input.label })
      }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["passkeys"] })
  });
}

export function useDeletePasskey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      apiRequest(`/api/auth/webauthn/credentials/${encodeURIComponent(id)}`, { method: "DELETE" }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["passkeys"] })
  });
}
