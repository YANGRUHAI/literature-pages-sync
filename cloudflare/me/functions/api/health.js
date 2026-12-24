import { handleHealth } from "../_lib/graphrag.js";

export async function onRequestGet(context) {
  return handleHealth(context.env);
}
