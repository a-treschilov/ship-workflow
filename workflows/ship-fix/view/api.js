async function get(path, params = {}) {
  const res = await fetch(path + "?" + new URLSearchParams(params), {
    cache: "no-store",
  });
  const data = await res.json();
  if (!res.ok) throw Error(data.error || res.statusText);
  return data;
}

export const getRuns = () => get("/api/runs");
export const getSnapshot = (selected) => get("/api/run", selected);
export const getAnalysis = (selected, signature) =>
  get("/api/analysis", { ...selected, signature });
export const getArtifact = (selected, path) =>
  get("/api/artifact", { ...selected, path });
