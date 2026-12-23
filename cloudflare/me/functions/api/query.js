import { handleQuery } from "../_lib/graphrag.js";

export async function onRequestGet(context) {
  return handleQuery(context.request, context.env);
}

export async function onRequestPost(context) {
  return handleQuery(context.request, context.env);
}
