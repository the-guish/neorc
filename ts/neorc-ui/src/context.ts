// What neorc's root component gives every page: the manager's API.
import { createContext, useContext } from "react";

import { createApi, type Api } from "./api";

export interface Neorc {
  api: Api;
}

/** Outside the root component, as in a test of one page: the API at /neorc/. */
export const NeorcContext = createContext<Neorc>({ api: createApi("/neorc/") });

export function useApi(): Api {
  return useContext(NeorcContext).api;
}
