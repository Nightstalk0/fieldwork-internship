(function () {
  const minimumRequestInterval = 1000;
  const requestTimeout = 12000;
  let lastRequestAt = 0;
  let requestQueue = Promise.resolve();

  const abortableDelay = (duration, signal) => new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Address search was cancelled.", "AbortError"));
      return;
    }
    const timer = window.setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, duration);
    const onAbort = () => {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      reject(new DOMException("Address search was cancelled.", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });

  const fetchWithinRateLimit = (url, signal) => {
    const request = requestQueue.then(async () => {
      const delay = Math.max(0, minimumRequestInterval - (Date.now() - lastRequestAt));
      if (delay) await abortableDelay(delay, signal);
      if (signal?.aborted) throw new DOMException("Address search was cancelled.", "AbortError");
      lastRequestAt = Date.now();
      return fetch(url, {
        signal,
        headers: { "Accept-Language": "en-PH,en" },
      });
    });
    requestQueue = request.then(() => undefined, () => undefined);
    return request;
  };

  const requestJson = async (url, signal) => {
    if (signal?.aborted) throw new DOMException("Address search was cancelled.", "AbortError");
    const controller = new AbortController();
    let timedOut = false;
    const abortForCaller = () => controller.abort();
    signal?.addEventListener("abort", abortForCaller, { once: true });
    const timer = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, requestTimeout);

    try {
      const response = await fetchWithinRateLimit(url, controller.signal);
      if (response.status === 429) {
        throw new Error("OpenStreetMap is rate-limiting address searches. Wait a moment and try again.");
      }
      if (!response.ok) {
        throw new Error("OpenStreetMap address search is temporarily unavailable. Try again or place the map pin manually.");
      }
      try {
        return await response.json();
      } catch (error) {
        if (error?.name === "AbortError") throw error;
        throw new Error("OpenStreetMap returned an unreadable address response. Try again or place the map pin manually.");
      }
    } catch (error) {
      if (signal?.aborted) throw new DOMException("Address search was cancelled.", "AbortError");
      if (timedOut) throw new Error("Address search took too long. Try again or place the map pin manually.");
      if (error?.name === "AbortError") throw error;
      if (error instanceof Error && error.message.startsWith("OpenStreetMap")) throw error;
      throw new Error("Could not connect to OpenStreetMap. Check your connection and try again.");
    } finally {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", abortForCaller);
    }
  };

  const search = async (query, { signal, limit = 5, countryCodes = "ph" } = {}) => {
    const normalizedQuery = String(query || "").trim();
    if (!normalizedQuery) return [];
    if (normalizedQuery.length > 240) {
      throw new Error("Enter an address shorter than 241 characters.");
    }

    // A short settle delay reduces duplicate lookups from rapid repeated actions.
    await abortableDelay(200, signal);
    const url = new URL("https://nominatim.openstreetmap.org/search");
    url.search = new URLSearchParams({
      q: normalizedQuery,
      format: "jsonv2",
      limit: String(Math.min(Math.max(Number(limit) || 5, 1), 5)),
      countrycodes: countryCodes,
      addressdetails: "1",
    });
    const results = await requestJson(url, signal);
    if (!Array.isArray(results)) {
      throw new Error("OpenStreetMap returned an unexpected address response. Try again.");
    }
    return results.map((result) => {
      const latitude = Number(result?.lat);
      const longitude = Number(result?.lon);
      const displayName = typeof result?.display_name === "string" ? result.display_name.trim() : "";
      if (
        !displayName
        || !Number.isFinite(latitude) || latitude < -90 || latitude > 90
        || !Number.isFinite(longitude) || longitude < -180 || longitude > 180
      ) return null;
      return { display_name: displayName, lat: latitude, lon: longitude };
    }).filter(Boolean);
  };

  const reverse = async (latitude, longitude, { signal } = {}) => {
    const lat = Number(latitude);
    const lon = Number(longitude);
    if (!Number.isFinite(lat) || lat < -90 || lat > 90 || !Number.isFinite(lon) || lon < -180 || lon > 180) {
      throw new Error("The selected map pin has invalid coordinates.");
    }
    const url = new URL("https://nominatim.openstreetmap.org/reverse");
    url.search = new URLSearchParams({
      lat: String(lat),
      lon: String(lon),
      format: "jsonv2",
      zoom: "18",
      addressdetails: "1",
      "accept-language": "en-PH,en",
    });
    const result = await requestJson(url, signal);
    if (!result || typeof result !== "object") {
      throw new Error("OpenStreetMap returned no readable address for this pin.");
    }
    return result;
  };

  window.fieldworkNominatim = { search, reverse };
})();
