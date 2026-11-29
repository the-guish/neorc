// The page the manager serves at /ui/: the sign-in, then neorc for the person
// signed in. The page helper of oneberth-access signs people in.
import { lazy, Suspense, useEffect, useState } from "react";

import type { Auth, Principal } from "./auth";
import { detailOf, onUnauthorized } from "./request";
import { hrefOf, navigateTo, useHashRoute } from "./router";
import "./tokens.css";
import "./neorc.css";

// The application loads once someone is signed in: the sign-in stays light.
const NeorcApp = lazy(async () => ({ default: (await import("./NeorcApp")).NeorcApp }));

type Signed = { state: "reading" } | { state: "failed"; why: string } | { state: "read"; principal: Principal | null };

export function Standalone({ auth, api = "/neorc/" }: Readonly<{ auth: Auth; api?: string }>) {
  const [signed, setSigned] = useState<Signed>({ state: "reading" });
  const route = useHashRoute();
  useEffect(() => {
    let current = true;
    auth.session().then(
      ({ principal }) => current && setSigned({ state: "read", principal }),
      (failure: unknown) => current && setSigned({ state: "failed", why: detailOf(failure) }),
    );
    // A 401 says the session ended: the sign-in comes back.
    const stop = onUnauthorized(() => setSigned({ state: "read", principal: null }));
    return () => {
      current = false;
      stop();
    };
  }, [auth]);

  if (signed.state === "reading") return null;
  if (signed.state === "failed") {
    return (
      <div className="neorc-app">
        <p role="alert" className="neorc-signin">
          Could not ask who is signed in: {signed.why}
        </p>
      </div>
    );
  }
  if (signed.principal === null) {
    return (
      <div className="neorc-app">
        <main className="neorc-signin">
          <h1>neorc</h1>
          <button type="button" className="neorc-primary" onClick={() => auth.signIn()}>
            Sign in
          </button>
        </main>
      </div>
    );
  }
  const account = (
    <>
      <span title={signed.principal.name}>{signed.principal.name}</span>
      <button type="button" className="neorc-link" onClick={() => void auth.signOut()}>
        Sign out
      </button>
    </>
  );
  return (
    <Suspense fallback={null}>
      <NeorcApp route={route} navigate={navigateTo} href={hrefOf} api={api} account={account} />
    </Suspense>
  );
}
