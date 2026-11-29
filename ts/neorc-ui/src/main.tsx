// The page the neorc-ui wheel ships and the manager serves under /ui/.
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";

import { loadAuth } from "./auth";
import { Standalone } from "./Standalone";

const root = document.getElementById("root");
if (root === null) {
  throw new Error("index.html has no #root");
}

const page = createRoot(root);
loadAuth().then(
  (auth) =>
    page.render(
      <StrictMode>
        <Standalone auth={auth} />
      </StrictMode>,
    ),
  (failure: unknown) =>
    page.render(<p role="alert">Could not load the sign-in from the manager: {String(failure)}</p>),
);
