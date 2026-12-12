/**
 * Interactive location picker and CEP lookup for the unit form.
 *
 * Django owns validation and persistence. CEP lookup starts after eight digits;
 * the returned location is a starting point that the user can adjust on the map.
 */
(() => {
    "use strict";

    const form = document.querySelector("[data-unit-location-form]");
    const mapElement = document.getElementById("unit-map");
    const statusElement = document.getElementById("unit-location-status");
    const latitudeInput = document.getElementById("unit-map-latitude");
    const longitudeInput = document.getElementById("unit-map-longitude");
    const postalCodeInput = document.getElementById("unit-postal-code");
    const clearButton = document.getElementById("unit-map-clear");

    if (!form || !mapElement || !statusElement) {
        return;
    }

    const message = (name) => form.dataset[name] || "";
    const setStatus = (text) => {
        statusElement.textContent = text;
    };

    if (!window.L) {
        mapElement.classList.add("unit-location-map-unavailable");
        mapElement.textContent = message("mapUnavailable");
        setStatus(message("mapUnavailable"));
        return;
    }

    const map = window.L.map(mapElement, {
        center: [-14.235, -51.9253],
        zoom: 4,
        scrollWheelZoom: true,
        attributionControl: true,
    });

    window.L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a>',
    }).addTo(map);

    let selectedMarker = null;
    let markerSource = "";

    /** Update the visible coordinate fields when the user picks a map point. */
    const showCoordinates = (latitude, longitude) => {
        if (latitudeInput) {
            latitudeInput.value = latitude.toFixed(6);
        }
        if (longitudeInput) {
            longitudeInput.value = longitude.toFixed(6);
        }
        setStatus(message("mapSelected"));
    };

    /** Place or move the single draggable marker and report its coordinates. */
    const selectPoint = (latitude, longitude, source = "manual") => {
        const point = window.L.latLng(latitude, longitude);
        markerSource = source;

        if (selectedMarker) {
            selectedMarker.setLatLng(point);
        } else {
            selectedMarker = window.L.marker(point, { draggable: true }).addTo(map);
            selectedMarker.on("dragend", () => {
                markerSource = "manual";
                const markerPoint = selectedMarker.getLatLng();
                showCoordinates(markerPoint.lat, markerPoint.lng);
            });
        }

        showCoordinates(point.lat, point.lng);
    };

    // Restore the saved point when editing an existing unit.
    if (latitudeInput?.value && longitudeInput?.value) {
        const latitude = Number(latitudeInput.value);
        const longitude = Number(longitudeInput.value);
        if (
            Number.isFinite(latitude)
            && latitude >= -90
            && latitude <= 90
            && Number.isFinite(longitude)
            && longitude >= -180
            && longitude <= 180
        ) {
            selectPoint(latitude, longitude, "saved");
            map.setView([latitude, longitude], 15);
        }
    }

    /** Remove the selected point and its visible coordinates. */
    const clearSelectedPoint = () => {
        if (selectedMarker) {
            map.removeLayer(selectedMarker);
            selectedMarker = null;
        }
        markerSource = "";
        if (latitudeInput) {
            latitudeInput.value = "";
        }
        if (longitudeInput) {
            longitudeInput.value = "";
        }
    };

    const addressFields = [
        document.getElementById("unit-street-address"),
        document.getElementById("unit-neighborhood"),
        document.getElementById("unit-city"),
        document.getElementById("unit-state"),
    ].filter(Boolean);
    const autoFilledValues = new Map();

    /** Preserve manual edits so later CEP lookups do not overwrite them. */
    addressFields.forEach((field) => {
        ["input", "change"].forEach((eventName) => {
            field.addEventListener(eventName, () => {
                if (autoFilledValues.get(field) !== field.value) {
                    autoFilledValues.delete(field);
                }
            });
        });
    });

    /** Clear only values and map coordinates previously filled from a CEP. */
    const clearPreviousPostalData = () => {
        autoFilledValues.forEach((value, field) => {
            if (field.value === value) {
                field.value = "";
            }
        });
        autoFilledValues.clear();

        if (markerSource === "postal") {
            clearSelectedPoint();
        }
    };

    /** Fill an empty field or replace the value from the previous CEP lookup. */
    const fillAddressField = (field, value) => {
        const normalizedValue = String(value || "").trim();
        if (!field || !normalizedValue) {
            return;
        }

        const previousAutoFill = autoFilledValues.get(field);
        if (field.value.trim() && field.value !== previousAutoFill) {
            return;
        }

        field.value = normalizedValue;
        autoFilledValues.set(field, normalizedValue);
    };

    let postalLookupTimer = null;
    let postalLookupController = null;
    let lastRequestedPostalCode = "";

    /** Format the CEP for display while the server stores only its digits. */
    const formatPostalCode = (value) => {
        const digits = value.replace(/\D/g, "").slice(0, 8);
        return digits.length > 5 ? `${digits.slice(0, 5)}-${digits.slice(5)}` : digits;
    };

    if (postalCodeInput) {
        postalCodeInput.value = formatPostalCode(postalCodeInput.value);
    }

    /** Look up one complete CEP and fill the address and map when available. */
    const lookupPostalCode = async (postalCode) => {
        if (postalCode.length !== 8 || lastRequestedPostalCode === postalCode) {
            return;
        }

        postalLookupController?.abort();
        const controller = new AbortController();
        postalLookupController = controller;
        lastRequestedPostalCode = postalCode;
        setStatus(message("postalLoading"));

        try {
            const response = await fetch(
                `https://brasilapi.com.br/api/cep/v2/${postalCode}`,
                {
                    headers: { Accept: "application/json" },
                    credentials: "omit",
                    referrerPolicy: "strict-origin-when-cross-origin",
                    signal: controller.signal,
                },
            );

            if (controller.signal.aborted) {
                return;
            }
            if (response.status === 400 || response.status === 404) {
                setStatus(message("postalNotFound"));
                return;
            }
            if (!response.ok) {
                throw new Error(`Postal code lookup returned HTTP ${response.status}.`);
            }

            const address = await response.json();
            const currentPostalCode = postalCodeInput?.value.replace(/\D/g, "") || "";
            if (controller.signal.aborted || currentPostalCode !== postalCode) {
                return;
            }

            const hasAddress = [address.street, address.neighborhood, address.city, address.state]
                .some((value) => String(value || "").trim());
            if (!hasAddress) {
                setStatus(message("postalNotFound"));
                return;
            }

            fillAddressField(
                document.getElementById("unit-street-address"),
                address.street,
            );
            fillAddressField(
                document.getElementById("unit-neighborhood"),
                address.neighborhood,
            );
            fillAddressField(
                document.getElementById("unit-city"),
                address.city,
            );
            fillAddressField(
                document.getElementById("unit-state"),
                address.state,
            );

            const coordinates = address.location?.coordinates || {};
            const latitude = coordinates.latitude === "" || coordinates.latitude == null
                ? Number.NaN
                : Number(coordinates.latitude);
            const longitude = coordinates.longitude === "" || coordinates.longitude == null
                ? Number.NaN
                : Number(coordinates.longitude);

            if (
                Number.isFinite(latitude)
                && latitude >= -90
                && latitude <= 90
                && Number.isFinite(longitude)
                && longitude >= -180
                && longitude <= 180
            ) {
                selectPoint(latitude, longitude, "postal");
                map.setView([latitude, longitude], 15);
            }

            setStatus(message("postalLoaded"));
        } catch (error) {
            if (!controller.signal.aborted) {
                setStatus(message("postalError"));
            }
        } finally {
            if (postalLookupController === controller) {
                postalLookupController = null;
            }
        }
    };

    /** Debounce keystrokes and query only when the CEP has eight digits. */
    postalCodeInput?.addEventListener("input", () => {
        postalCodeInput.value = formatPostalCode(postalCodeInput.value);
        const postalCode = postalCodeInput.value.replace(/\D/g, "");
        window.clearTimeout(postalLookupTimer);

        if (postalCode !== lastRequestedPostalCode) {
            postalLookupController?.abort();
            postalLookupController = null;
            lastRequestedPostalCode = "";
            clearPreviousPostalData();
        }

        if (postalCode.length !== 8) {
            return;
        }

        postalLookupTimer = window.setTimeout(() => {
            void lookupPostalCode(postalCode);
        }, 350);
    });

    map.on("click", (event) => {
        selectPoint(event.latlng.lat, event.latlng.lng);
    });

    clearButton?.addEventListener("click", () => {
        clearSelectedPoint();
        setStatus(message("mapReady"));
    });

    setStatus(message("mapReady"));
    window.requestAnimationFrame(() => map.invalidateSize());
})();
