(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.FieldworkDeviceGeolocation = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  class GeolocationFailure extends Error {
    constructor(code, message) {
      super(message);
      this.name = "GeolocationFailure";
      this.code = code;
    }
  }

  const validatePosition = (position, now = Date.now()) => {
    const latitude = position?.coords?.latitude;
    const longitude = position?.coords?.longitude;
    const accuracy = position?.coords?.accuracy;
    const timestamp = position?.timestamp;
    if (!Number.isFinite(latitude) || latitude < -90 || latitude > 90
      || !Number.isFinite(longitude) || longitude < -180 || longitude > 180) {
      throw new GeolocationFailure("invalid", "Your device returned invalid coordinates. Retry location access.");
    }
    if (!Number.isFinite(accuracy) || accuracy <= 0) {
      throw new GeolocationFailure("invalid", "Your device did not return valid GPS accuracy. Retry location access.");
    }
    if (!Number.isFinite(timestamp) || timestamp <= 0 || now - timestamp > 30000 || timestamp - now > 30000) {
      throw new GeolocationFailure("stale", "The device location was stale. Request a fresh location and try again.");
    }
    return { latitude, longitude, accuracy, timestamp };
  };

  const errorForBrowser = (error) => {
    if (error?.code === 1) {
      return new GeolocationFailure("denied", "Location permission was denied. Allow location access in your browser, then retry.");
    }
    if (error?.code === 2) {
      return new GeolocationFailure("unavailable", "Your device could not determine a location. Move to an area with a clearer GPS signal, then retry.");
    }
    if (error?.code === 3) {
      return new GeolocationFailure("timeout", "The GPS request timed out. Keep the page open and retry.");
    }
    return new GeolocationFailure("unavailable", "Location access failed. Check your device settings and retry.");
  };

  const getCurrentPosition = ({ geolocation, timeoutMs = 20000, now = Date.now } = {}) => {
    const source = geolocation || globalThis.navigator?.geolocation;
    if (!source || typeof source.getCurrentPosition !== "function") {
      return Promise.reject(new GeolocationFailure("unsupported", "This browser does not support device location."));
    }
    return new Promise((resolve, reject) => {
      try {
        source.getCurrentPosition(
          (position) => {
            try {
              resolve(validatePosition(position, now()));
            } catch (error) {
              reject(error);
            }
          },
          (error) => reject(errorForBrowser(error)),
          { enableHighAccuracy: true, timeout: timeoutMs, maximumAge: 0 },
        );
      } catch {
        reject(new GeolocationFailure("unavailable", "Location access failed. Check your device settings and retry."));
      }
    });
  };

  const isValidWorksiteSubmission = ({ name, address, latitude, longitude, accuracy, maximumAccuracy }) => {
    if (!String(name || "").trim() || !String(address || "").trim()) return false;
    if (latitude === "" || latitude === null || latitude === undefined
      || longitude === "" || longitude === null || longitude === undefined) return false;
    const lat = Number(latitude);
    const lon = Number(longitude);
    if (!Number.isFinite(lat) || lat < -90 || lat > 90 || !Number.isFinite(lon) || lon < -180 || lon > 180) {
      return false;
    }
    if (accuracy === "" || accuracy === null || accuracy === undefined) return true;
    const reportedAccuracy = Number(accuracy);
    const maximum = Number(maximumAccuracy);
    return Number.isFinite(reportedAccuracy) && reportedAccuracy > 0
      && Number.isFinite(maximum) && maximum > 0 && reportedAccuracy <= maximum;
  };

  const isFreshReading = (timestamp, now = Date.now(), maximumAgeMs = 30000) => (
    Number.isFinite(timestamp)
    && timestamp > 0
    && timestamp - now <= maximumAgeMs
    && now - timestamp <= maximumAgeMs
  );

  return { GeolocationFailure, getCurrentPosition, isFreshReading, isValidWorksiteSubmission, validatePosition };
});
