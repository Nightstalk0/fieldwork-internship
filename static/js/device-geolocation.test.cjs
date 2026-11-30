const test = require("node:test");
const assert = require("node:assert/strict");
const { getCurrentPosition, validatePosition } = require("./device-geolocation.js");

const now = 1_800_000_000_000;
const position = (latitude = 14.6, longitude = 121.0, accuracy = 12, timestamp = now) => ({
  coords: { latitude, longitude, accuracy },
  timestamp,
});

test("requests a fresh high-accuracy device reading and returns its measured values", async () => {
  let options;
  const measured = position(14.612345, 121.098765, 240);
  const result = await getCurrentPosition({
    now: () => now,
    geolocation: {
      getCurrentPosition(success, _error, requestedOptions) {
        options = requestedOptions;
        success(measured);
      },
    },
  });

  assert.deepEqual(result, {
    latitude: 14.612345,
    longitude: 121.098765,
    accuracy: 240,
    timestamp: now,
  });
  assert.deepEqual(options, { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 });
});

test("does not reject an inside reading merely because reported accuracy is large", () => {
  assert.equal(validatePosition(position(0, 0, 5000), now).accuracy, 5000);
});

test("rejects invalid, stale, and future-dated device readings", () => {
  for (const invalid of [
    position(91, 0),
    position(0, -181),
    position(0, 0, 0),
    position(0, 0, 10, now - 30001),
    position(0, 0, 10, now + 30001),
  ]) {
    assert.throws(() => validatePosition(invalid, now), { name: "GeolocationFailure" });
  }
});

test("reports permission denial, unavailable GPS, and timeout separately", async () => {
  for (const [code, expected] of [[1, "denied"], [2, "unavailable"], [3, "timeout"]]) {
    await assert.rejects(
      getCurrentPosition({ geolocation: { getCurrentPosition(_success, error) { error({ code }); } } }),
      (error) => error.name === "GeolocationFailure" && error.code === expected,
    );
  }
});

test("reports unsupported browser geolocation without using a fallback", async () => {
  await assert.rejects(
    getCurrentPosition({ geolocation: null }),
    (error) => error.name === "GeolocationFailure" && error.code === "unsupported",
  );
});
