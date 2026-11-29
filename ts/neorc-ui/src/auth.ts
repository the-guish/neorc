// Sign-in and the session, through oneberth-access's page helper: the
// manager serves it at /auth/oneberth.js. In the shell's frame, `signIn`
// opens a new window, and the frame reloads when the sign-in ends.

/** Who is signed in, as `GET /auth/session` says. */
export interface Principal {
  subject: string;
  issuer: string;
  name: string;
  email: string | null;
  roles: string[];
  permissions: string[];
}

export interface Session {
  principal: Principal | null;
}

/** The page helper's three functions. */
export interface Auth {
  session(): Promise<Session>;
  /** For a click handler: a browser blocks a window that opens without a click. */
  signIn(): void;
  signOut(): Promise<void>;
}

/** Where the manager serves the page helper. */
const HELPER = "/auth/oneberth.js";

/** The page helper, loaded from the manager at run time, not bundled. */
export function loadAuth(): Promise<Auth> {
  return import(/* @vite-ignore */ HELPER) as Promise<Auth>;
}
