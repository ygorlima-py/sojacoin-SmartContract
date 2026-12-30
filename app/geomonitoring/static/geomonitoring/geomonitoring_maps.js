/* Interactive Leaflet maps (Satellite/OSM, plot display, farm point picker, and polygon draw/edit). */
(function () {
    "use strict";

    const DEFAULT_CENTER = [-12.55, -55.72];
    const DEFAULT_ZOOM = 6;
    const PLOT_STYLE = {
        color: "#1E6B3C",
        weight: 2.5,
        opacity: 0.95,
        fillColor: "#2E8B57",
        fillOpacity: 0.28,
    };
    const PLOT_HIGHLIGHT_STYLE = {
        color: "#14532D",
        weight: 3.5,
        fillColor: "#22C55E",
        fillOpacity: 0.42,
    };
    const PLOT_STATUS_STYLES = {
        clean: {
            base: PLOT_STYLE,
            highlight: PLOT_HIGHLIGHT_STYLE,
        },
        warning: {
            base: {
                color: "#B45309",
                weight: 2.5,
                opacity: 0.95,
                fillColor: "#F59E0B",
                fillOpacity: 0.24,
            },
            highlight: {
                color: "#92400E",
                weight: 3.5,
                fillColor: "#F59E0B",
                fillOpacity: 0.38,
            },
        },
        blocked: {
            base: {
                color: "#B91C1C",
                weight: 2.5,
                opacity: 0.95,
                fillColor: "#EF4444",
                fillOpacity: 0.24,
            },
            highlight: {
                color: "#7F1D1D",
                weight: 3.5,
                fillColor: "#EF4444",
                fillOpacity: 0.38,
            },
        },
    };
    const OVERLAP_STYLES = {
        blocked: {
            color: "#B91C1C",
            weight: 2.5,
            opacity: 0.98,
            fillColor: "#DC2626",
            fillOpacity: 0.46,
        },
        warning: {
            color: "#B45309",
            weight: 2.5,
            opacity: 0.98,
            fillColor: "#F59E0B",
            fillOpacity: 0.42,
        },
        info: {
            color: "#1D4ED8",
            weight: 2,
            opacity: 0.95,
            dashArray: "5 4",
            fillColor: "#3B82F6",
            fillOpacity: 0.16,
        },
    };
    const CONTEXT_PLOT_STYLE = {
        color: "#64748B",
        weight: 1.5,
        dashArray: "4 4",
        fillColor: "#94A3B8",
        fillOpacity: 0.14,
    };

    function parseJsonScript(elementId) {
        if (!elementId) return null;
        const el = document.getElementById(elementId);
        if (!el) return null;
        try {
            return JSON.parse(el.textContent || "null");
        } catch (_err) {
            return null;
        }
    }

    function createBaseLayers(preferSatellite) {
        const isDark = document.documentElement.classList.contains("dark");
        const satellite = L.tileLayer(
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
            {
                maxZoom: 19,
                attribution: "Esri World Imagery",
            }
        );
        const osm = isDark
            ? L.tileLayer(
                  "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png",
                  {
                      maxZoom: 19,
                      subdomains: "abcd",
                      attribution: "&copy; OpenStreetMap &copy; CARTO",
                  }
              )
            : L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
                  maxZoom: 19,
                  attribution: "&copy; OpenStreetMap",
              });
        return {
            defaultLayer: preferSatellite ? satellite : osm,
            baseMaps: {
                Satélite: satellite,
                Mapa: osm,
            },
        };
    }

    function computeSphericalRingAreaSqMeters(latlngs) {
        if (!latlngs || latlngs.length < 3) return 0;
        const radius = 6378137.0;
        const degToRad = Math.PI / 180.0;
        let area = 0;
        const count = latlngs.length;
        for (let i = 0; i < count; i += 1) {
            const p1 = latlngs[i];
            const p2 = latlngs[(i + 1) % count];
            const lon1 = p1.lng * degToRad;
            const lon2 = p2.lng * degToRad;
            const lat1 = p1.lat * degToRad;
            const lat2 = p2.lat * degToRad;
            area += (lon2 - lon1) * (2 + Math.sin(lat1) + Math.sin(lat2));
        }
        return Math.abs((area * radius * radius) / 2.0);
    }

    function computeGeoJsonAreaHa(geojson) {
        if (!geojson || !geojson.features) return 0;
        let totalSqm = 0;
        const addPolygon = (coords) => {
            if (!coords || !coords.length) return;
            const outer = coords[0].map((c) => ({ lng: c[0], lat: c[1] }));
            totalSqm += computeSphericalRingAreaSqMeters(outer);
            for (let i = 1; i < coords.length; i += 1) {
                const hole = coords[i].map((c) => ({ lng: c[0], lat: c[1] }));
                totalSqm -= computeSphericalRingAreaSqMeters(hole);
            }
        };
        geojson.features.forEach((feature) => {
            const geom = feature && feature.geometry;
            if (!geom) return;
            if (geom.type === "Polygon") {
                addPolygon(geom.coordinates);
            } else if (geom.type === "MultiPolygon") {
                (geom.coordinates || []).forEach(addPolygon);
            }
        });
        return Math.max(0, totalSqm / 10000.0);
    }

    function escapeHtml(text) {
        const div = document.createElement("div");
        div.textContent = text == null ? "" : String(text);
        return div.innerHTML;
    }

    function resolvePlotStylePair(feature) {
        const status = feature && feature.properties ? feature.properties.compliance_status : "";
        return PLOT_STATUS_STYLES[status] || PLOT_STATUS_STYLES.clean;
    }

    function addPlotLayer(map, plotsGeojson, styleOverride) {
        if (!plotsGeojson || !plotsGeojson.features || !plotsGeojson.features.length) {
            return null;
        }
        const layer = L.geoJSON(plotsGeojson, {
            style: (feature) => styleOverride || resolvePlotStylePair(feature).base,
            onEachFeature: (feature, featureLayer) => {
                const props = feature.properties || {};
                const statusLabels = {
                    clean: "Conforme",
                    warning: "Atenção / Alerta",
                    blocked: "Irregular / Bloqueado",
                };
                const statusLine = props.compliance_status && statusLabels[props.compliance_status]
                    ? `<div class="text-[11px] font-medium text-ink-muted">Compliance: ${escapeHtml(statusLabels[props.compliance_status])}</div>`
                    : "";
                const link = props.detail_url
                    ? `<a href="${escapeHtml(props.detail_url)}" class="font-semibold text-brand-text underline">Abrir talhão</a>`
                    : "";
                const farmLine = props.farm_name
                    ? `<div class="text-[11px] text-ink-muted">${escapeHtml(props.farm_name)}</div>`
                    : "";
                featureLayer.bindPopup(
                    `<div class="space-y-1 text-[12px]">
                        <div class="font-semibold text-ink">${escapeHtml(props.name || "Talhão")}</div>
                        ${farmLine}
                        <div class="text-ink-muted">Área: <strong>${escapeHtml(props.area_ha || "0.00")} ha</strong></div>
                        ${statusLine}
                        ${link}
                    </div>`
                );
                if (!styleOverride) {
                    const pair = resolvePlotStylePair(feature);
                    featureLayer.on("mouseover", () => featureLayer.setStyle(pair.highlight));
                    featureLayer.on("mouseout", () => featureLayer.setStyle(pair.base));
                }
            },
        }).addTo(map);
        return layer;
    }

    function addOverlapsLayer(map, overlapsGeojson, layersControl) {
        if (!overlapsGeojson || !overlapsGeojson.features || !overlapsGeojson.features.length) {
            return null;
        }
        const layer = L.geoJSON(overlapsGeojson, {
            style: (feature) => {
                const severity = feature && feature.properties ? feature.properties.severity : "info";
                return OVERLAP_STYLES[severity] || OVERLAP_STYLES.info;
            },
            onEachFeature: (feature, featureLayer) => {
                const props = feature.properties || {};
                const titleLine = props.name
                    ? `<div class="font-medium text-ink">${escapeHtml(props.name)}</div>`
                    : "";
                const extLine = props.external_id
                    ? `<div class="font-mono text-[10.5px] text-ink-muted">ID: ${escapeHtml(props.external_id)}</div>`
                    : "";
                const dateLine = props.reference_date
                    ? `<div class="text-[11px] text-ink-muted">Data ref.: ${escapeHtml(props.reference_date)}</div>`
                    : "";
                featureLayer.bindPopup(
                    `<div class="space-y-1 text-[12px]">
                        <div class="font-semibold text-ink">${escapeHtml(props.layer_label || props.layer || "Sobreposição")}</div>
                        ${titleLine}
                        ${extLine}
                        <div class="text-ink-muted">Sobreposição: <strong>${escapeHtml(props.overlap_ha || "0.00")} ha</strong></div>
                        ${dateLine}
                    </div>`
                );
            },
        }).addTo(map);
        if (layersControl) {
            layersControl.addOverlay(layer, "Sobreposições");
        }
        return layer;
    }

    function addFarmPointsLayer(map, pointsGeojson) {
        if (!pointsGeojson || !pointsGeojson.features || !pointsGeojson.features.length) {
            return null;
        }
        return L.geoJSON(pointsGeojson, {
            pointToLayer: (feature, latlng) => {
                const props = feature.properties || {};
                const marker = L.circleMarker(latlng, {
                    radius: 7,
                    color: "#FFFFFF",
                    weight: 2,
                    fillColor: "#1E6B3C",
                    fillOpacity: 0.95,
                });
                const loc = [props.municipality, props.state_uf].filter(Boolean).join(" / ");
                const link = props.detail_url
                    ? `<div class="mt-1"><a href="${escapeHtml(props.detail_url)}" class="font-semibold text-brand-text underline">Ver fazenda</a></div>`
                    : "";
                marker.bindPopup(
                    `<div class="text-[12px]">
                        <div class="font-semibold text-ink">${escapeHtml(props.name || "Fazenda")}</div>
                        ${loc ? `<div class="text-ink-muted">${escapeHtml(loc)}</div>` : ""}
                        ${link}
                    </div>`
                );
                return marker;
            },
        }).addTo(map);
    }

    function fitMapToLayers(map, layers) {
        const validBounds = [];
        layers.forEach((layer) => {
            if (!layer || !layer.getBounds) return;
            const bounds = layer.getBounds();
            if (bounds && bounds.isValid()) {
                validBounds.push(bounds);
            }
        });
        if (!validBounds.length) {
            map.setView(DEFAULT_CENTER, DEFAULT_ZOOM);
            return;
        }
        const combined = validBounds[0];
        for (let i = 1; i < validBounds.length; i += 1) {
            combined.extend(validBounds[i]);
        }
        map.fitBounds(combined, { padding: [28, 28], maxZoom: 16 });
    }

    async function fetchOpticalTileLayer(tilesUrl, dateValue, indexValue, isStale) {
        const url = `${tilesUrl}?date=${encodeURIComponent(dateValue)}&index=${encodeURIComponent(indexValue)}`;
        const response = await fetch(url, {
            headers: { Accept: "application/json" },
            credentials: "same-origin",
        });
        const payload = await response.json();
        if (response.status !== 202 || !payload.status_url) {
            return { ok: response.ok, payload };
        }

        const maxAttempts = 60;
        for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
            if (isStale && isStale()) {
                return { ok: false, aborted: true, payload: {} };
            }
            await new Promise((resolve) => window.setTimeout(resolve, 1000));
            if (isStale && isStale()) {
                return { ok: false, aborted: true, payload: {} };
            }
            const statusResp = await fetch(payload.status_url, {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
            });
            const statusData = await statusResp.json();
            if (!statusResp.ok) {
                return { ok: false, payload: statusData };
            }
            if (statusData.status === "SUCCESS") {
                const result = statusData.result || {};
                if (result.found === false) {
                    return {
                        ok: false,
                        payload: { error: result.error || "Nenhuma cena Sentinel-2 limpa encontrada." },
                    };
                }
                return { ok: true, payload: result };
            }
            if (statusData.status === "FAILURE") {
                return {
                    ok: false,
                    payload: { error: statusData.error || "Erro ao gerar camada óptica." },
                };
            }
        }
        return {
            ok: false,
            payload: { error: "Tempo limite excedido ao aguardar o Google Earth Engine." },
        };
    }

    function applyOpticalLegend(elements, data) {
        const { legendEl, indexLabelEl, minEl, maxEl, gradientEl, sceneEl } = elements;
        if (!legendEl || !data) return;
        if (indexLabelEl) indexLabelEl.textContent = String(data.index_name || "ndvi").toUpperCase();
        if (minEl) minEl.textContent = Number(data.min_value).toFixed(2);
        if (maxEl) maxEl.textContent = Number(data.max_value).toFixed(2);
        if (gradientEl && Array.isArray(data.palette) && data.palette.length >= 2) {
            gradientEl.style.background = `linear-gradient(to right, ${data.palette.join(", ")})`;
        }
        if (sceneEl) {
            const winText = data.window_start && data.window_end
                ? `${data.window_start} → ${data.window_end}`
                : "";
            const sceneText = data.latest_scene_id ? ` · ${data.latest_scene_id}` : "";
            sceneEl.textContent = `${winText}${sceneText}`;
        }
        legendEl.classList.remove("hidden");
        legendEl.classList.add("flex");
    }

    function setupOpticalTileTabs({ map, container, plotsLayer, overlapsLayer }) {
        const tilesUrl = container.dataset.opticalTilesUrl;
        const panel = container.closest("[data-plot-map-panel]");
        if (!tilesUrl || !panel) return;

        const tabButtons = panel.querySelectorAll("[data-map-tab]");
        const vigorControls = panel.querySelector("[data-vigor-controls]");
        const complianceLegend = panel.querySelector("[data-compliance-legend]");
        const vigorLegend = panel.querySelector("[data-vigor-legend]");
        const dateSelect = panel.querySelector("[data-vigor-date]");
        const indexSelect = panel.querySelector("[data-vigor-index]");
        const opacityInput = panel.querySelector("[data-vigor-opacity]");
        const opacityLabel = panel.querySelector("[data-vigor-opacity-label]");
        const statusEl = panel.querySelector("[data-vigor-status]");
        const indexLabelEl = panel.querySelector("[data-vigor-index-label]");
        const minEl = panel.querySelector("[data-vigor-min]");
        const maxEl = panel.querySelector("[data-vigor-max]");
        const gradientEl = panel.querySelector("[data-vigor-gradient]");
        const sceneEl = panel.querySelector("[data-vigor-scene]");

        let activeTab = "compliance";
        let opticalLayer = null;
        let lastKey = "";
        let activeRequestId = 0;

        function setStatus(text, isError) {
            if (!statusEl) return;
            statusEl.textContent = text || "";
            statusEl.classList.toggle("text-[#B91C1C]", Boolean(isError));
            statusEl.classList.toggle("text-[#5B665D]", !isError);
        }

        function currentOpacity() {
            const raw = opacityInput ? Number(opacityInput.value) : 85;
            return Math.max(0.2, Math.min(1, (Number.isFinite(raw) ? raw : 85) / 100));
        }

        function updateLegend(data) {
            applyOpticalLegend(
                {
                    legendEl: vigorLegend,
                    indexLabelEl,
                    minEl,
                    maxEl,
                    gradientEl,
                    sceneEl,
                },
                data
            );
        }

        function clearOpticalLayer() {
            if (opticalLayer && map.hasLayer(opticalLayer)) {
                map.removeLayer(opticalLayer);
            }
        }

        async function loadOpticalTiles() {
            if (!dateSelect || !dateSelect.value) return;
            const selectedDate = dateSelect.value;
            const selectedIndex = indexSelect ? indexSelect.value : "ndvi";
            const cacheKey = `${selectedDate}:${selectedIndex}`;

            if (cacheKey === lastKey && opticalLayer) {
                if (!map.hasLayer(opticalLayer)) {
                    opticalLayer.setOpacity(currentOpacity());
                    opticalLayer.addTo(map);
                }
                if (vigorLegend) {
                    vigorLegend.classList.remove("hidden");
                    vigorLegend.classList.add("flex");
                }
                return;
            }

            activeRequestId += 1;
            const requestId = activeRequestId;
            setStatus("Carregando mapa...", false);

            try {
                const { ok, aborted, payload } = await fetchOpticalTileLayer(
                    tilesUrl,
                    selectedDate,
                    selectedIndex,
                    () => requestId !== activeRequestId
                );
                if (aborted || requestId !== activeRequestId) return;
                if (!ok) {
                    clearOpticalLayer();
                    if (vigorLegend) vigorLegend.classList.add("hidden");
                    setStatus(payload.error || "Não foi possível carregar o mapa.", true);
                    return;
                }

                clearOpticalLayer();
                opticalLayer = L.tileLayer(payload.tile_url, {
                    opacity: currentOpacity(),
                    maxZoom: 18,
                    attribution: "Sentinel-2 · Google Earth Engine",
                });
                if (activeTab === "vigor") {
                    opticalLayer.addTo(map);
                }
                lastKey = cacheKey;
                updateLegend(payload);
                setStatus("", false);
            } catch (_err) {
                if (requestId !== activeRequestId) return;
                setStatus("Erro de rede ao carregar camada óptica.", true);
            }
        }

        function switchTab(nextTab) {
            activeTab = nextTab === "vigor" ? "vigor" : "compliance";
            tabButtons.forEach((btn) => {
                const isActive = btn.dataset.mapTab === activeTab;
                btn.setAttribute("aria-selected", isActive ? "true" : "false");
                btn.classList.toggle("bg-surface", isActive);
                btn.classList.toggle("font-semibold", isActive);
                btn.classList.toggle("text-ink", isActive);
                btn.classList.toggle("shadow-xs", isActive);
                btn.classList.toggle("font-medium", !isActive);
                btn.classList.toggle("text-ink-muted", !isActive);
            });

            if (activeTab === "vigor") {
                if (vigorControls) {
                    vigorControls.classList.remove("hidden");
                    vigorControls.classList.add("flex");
                }
                if (complianceLegend) complianceLegend.classList.add("hidden");
                if (overlapsLayer && map.hasLayer(overlapsLayer)) {
                    map.removeLayer(overlapsLayer);
                }
                if (plotsLayer) {
                    plotsLayer.setStyle({
                        fillOpacity: 0,
                        weight: 2.2,
                        color: "#ffffff",
                        opacity: 0.95,
                    });
                }
                loadOpticalTiles();
            } else {
                if (vigorControls) vigorControls.classList.add("hidden");
                if (vigorLegend) vigorLegend.classList.add("hidden");
                if (complianceLegend) complianceLegend.classList.remove("hidden");
                clearOpticalLayer();
                if (overlapsLayer && !map.hasLayer(overlapsLayer)) {
                    overlapsLayer.addTo(map);
                }
                if (plotsLayer) {
                    plotsLayer.resetStyle();
                }
            }
        }

        tabButtons.forEach((btn) => {
            btn.addEventListener("click", () => switchTab(btn.dataset.mapTab));
        });
        if (dateSelect) {
            dateSelect.addEventListener("change", () => {
                if (activeTab === "vigor") loadOpticalTiles();
            });
        }
        if (indexSelect) {
            indexSelect.addEventListener("change", () => {
                if (activeTab === "vigor") loadOpticalTiles();
            });
        }
        if (opacityInput) {
            opacityInput.addEventListener("input", () => {
                const pct = Math.round(currentOpacity() * 100);
                if (opacityLabel) opacityLabel.textContent = `${pct}%`;
                if (opticalLayer) opticalLayer.setOpacity(currentOpacity());
            });
        }
    }

    function initDisplayMaps() {
        document.querySelectorAll("[data-geo-display-map]").forEach((container) => {
            if (typeof L === "undefined") return;
            const preferSatellite = container.dataset.preferSatellite !== "false";
            const { defaultLayer, baseMaps } = createBaseLayers(preferSatellite);
            const map = L.map(container, { layers: [defaultLayer] });
            const layersControl = L.control.layers(baseMaps, null, { position: "topright" }).addTo(map);

            const plotsData = parseJsonScript(container.dataset.plotsId);
            const pointsData = parseJsonScript(container.dataset.pointsId);
            const overlapsData = parseJsonScript(container.dataset.overlapsId);
            const layers = [];
            const plotsLayer = addPlotLayer(map, plotsData);
            if (plotsLayer) layers.push(plotsLayer);
            const overlapsLayer = addOverlapsLayer(map, overlapsData, layersControl);
            if (overlapsLayer) layers.push(overlapsLayer);
            const pointsLayer = addFarmPointsLayer(map, pointsData);
            if (pointsLayer) layers.push(pointsLayer);
            fitMapToLayers(map, layers);
            setupOpticalTileTabs({ map, container, plotsLayer, overlapsLayer });
        });
    }

    function initFarmPointPicker() {
        document.querySelectorAll("[data-farm-point-picker]").forEach((container) => {
            if (typeof L === "undefined") return;
            const latInput = document.getElementById("farm-map-latitude");
            const lonInput = document.getElementById("farm-map-longitude");
            const clearBtn = document.getElementById("farm-map-clear");
            const statusEl = document.getElementById("farm-point-status");
            if (!latInput || !lonInput) return;

            const { defaultLayer, baseMaps } = createBaseLayers(true);
            const map = L.map(container, { layers: [defaultLayer] });
            L.control.layers(baseMaps, null, { position: "topright" }).addTo(map);

            let marker = null;
            const setMarker = (lat, lon, pan) => {
                if (marker) {
                    marker.setLatLng([lat, lon]);
                } else {
                    marker = L.marker([lat, lon], { draggable: true }).addTo(map);
                    marker.on("dragend", () => {
                        const pos = marker.getLatLng();
                        latInput.value = pos.lat.toFixed(6);
                        lonInput.value = pos.lng.toFixed(6);
                    });
                }
                latInput.value = lat.toFixed(6);
                lonInput.value = lon.toFixed(6);
                if (statusEl) {
                    statusEl.textContent = `Coordenada selecionada: ${lat.toFixed(6)}, ${lon.toFixed(6)}. Arraste o marcador se precisar ajustar.`;
                }
                if (pan) {
                    map.setView([lat, lon], 13);
                }
            };

            const initialLat = parseFloat(latInput.value);
            const initialLon = parseFloat(lonInput.value);
            if (Number.isFinite(initialLat) && Number.isFinite(initialLon)) {
                setMarker(initialLat, initialLon, true);
            } else {
                map.setView(DEFAULT_CENTER, DEFAULT_ZOOM);
            }

            map.on("click", (event) => setMarker(event.latlng.lat, event.latlng.lng, false));

            if (clearBtn) {
                clearBtn.addEventListener("click", () => {
                    if (marker) {
                        map.removeLayer(marker);
                        marker = null;
                    }
                    latInput.value = "";
                    lonInput.value = "";
                    if (statusEl) {
                        statusEl.textContent = "Clique no mapa para marcar a coordenada da sede (opcional).";
                    }
                });
            }
        });
    }

    function initPolygonDrawMaps() {
        document.querySelectorAll("[data-plot-draw-map]").forEach((container) => {
            if (typeof L === "undefined" || !L.Control || !L.Control.Draw) return;
            const hiddenInput = document.getElementById(container.dataset.geojsonInputId);
            const areaBadge = document.getElementById(container.dataset.areaBadgeId);
            if (!hiddenInput) return;

            const { defaultLayer, baseMaps } = createBaseLayers(true);
            const map = L.map(container, { layers: [defaultLayer] });
            L.control.layers(baseMaps, null, { position: "topright" }).addTo(map);

            const existingContextData = parseJsonScript(container.dataset.contextPlotsId);
            const existingPointData = parseJsonScript(container.dataset.contextPointsId);
            const fitLayers = [];

            const ctxPlotsLayer = addPlotLayer(map, existingContextData, CONTEXT_PLOT_STYLE);
            if (ctxPlotsLayer) fitLayers.push(ctxPlotsLayer);
            const ctxPointLayer = addFarmPointsLayer(map, existingPointData);
            if (ctxPointLayer) fitLayers.push(ctxPointLayer);

            const drawnItems = new L.FeatureGroup().addTo(map);
            const initialEditData = parseJsonScript(container.dataset.initialEditId);
            const allowMultiple = container.dataset.allowMultiple !== "false";

            if (initialEditData && initialEditData.features && initialEditData.features.length) {
                L.geoJSON(initialEditData, {
                    style: () => PLOT_STYLE,
                }).eachLayer((layer) => {
                    drawnItems.addLayer(layer);
                });
                fitLayers.push(drawnItems);
            }

            fitMapToLayers(map, fitLayers);

            const drawControl = new L.Control.Draw({
                position: "topleft",
                edit: {
                    featureGroup: drawnItems,
                    remove: true,
                },
                draw: {
                    polygon: {
                        allowIntersection: false,
                        showArea: true,
                        shapeOptions: PLOT_STYLE,
                    },
                    polyline: false,
                    rectangle: {
                        shapeOptions: PLOT_STYLE,
                    },
                    circle: false,
                    circlemarker: false,
                    marker: false,
                },
            });
            map.addControl(drawControl);

            const syncGeoJson = () => {
                const fc = drawnItems.toGeoJSON();
                if (!fc.features || !fc.features.length) {
                    hiddenInput.value = "";
                    if (areaBadge) areaBadge.textContent = "0,00 ha";
                    return;
                }
                hiddenInput.value = JSON.stringify(fc);
                const approxHa = computeGeoJsonAreaHa(fc);
                if (areaBadge) {
                    areaBadge.textContent = `~${approxHa.toLocaleString("pt-BR", {
                        minimumFractionDigits: 2,
                        maximumFractionDigits: 2,
                    })} ha`;
                }
            };

            if (initialEditData && initialEditData.features && initialEditData.features.length) {
                const initialHa = computeGeoJsonAreaHa(initialEditData);
                if (areaBadge) {
                    areaBadge.textContent = `${initialHa.toLocaleString("pt-BR", {
                        minimumFractionDigits: 2,
                        maximumFractionDigits: 2,
                    })} ha`;
                }
            }

            map.on(L.Draw.Event.CREATED, (event) => {
                if (!allowMultiple) {
                    drawnItems.clearLayers();
                }
                drawnItems.addLayer(event.layer);
                syncGeoJson();
            });
            map.on(L.Draw.Event.EDITED, syncGeoJson);
            map.on(L.Draw.Event.DELETED, syncGeoJson);

            container._geoMapInstance = map;
        });
    }

    function initPlotModeTabs() {
        const tabButtons = document.querySelectorAll("[data-plot-tab]");
        const panels = document.querySelectorAll("[data-plot-panel]");
        if (!tabButtons.length || !panels.length) return;

        const activateTab = (target) => {
            tabButtons.forEach((btn) => {
                const active = btn.dataset.plotTab === target;
                btn.setAttribute("aria-selected", active ? "true" : "false");
                btn.classList.toggle("bg-brand", active);
                btn.classList.toggle("text-white", active);
                btn.classList.toggle("bg-surface", !active);
                btn.classList.toggle("text-ink-muted", !active);
            });
            panels.forEach((panel) => {
                const visible = panel.dataset.plotPanel === target;
                panel.classList.toggle("hidden", !visible);
            });
            if (target === "draw") {
                document.querySelectorAll("[data-plot-draw-map]").forEach((container) => {
                    if (container._geoMapInstance) {
                        setTimeout(() => container._geoMapInstance.invalidateSize(), 60);
                    }
                });
            }
        };

        tabButtons.forEach((btn) => {
            btn.addEventListener("click", () => activateTab(btn.dataset.plotTab));
        });
    }

    function initDropzones() {
        document.querySelectorAll("[data-geo-dropzone]").forEach((zone) => {
            const input = zone.querySelector('input[type="file"]');
            const fileNameEl = zone.querySelector("[data-dropzone-filename]");
            if (!input || !fileNameEl) return;

            const showFile = (files) => {
                if (!files || !files.length) return;
                const file = files[0];
                const sizeKb = (file.size / 1024).toFixed(1);
                fileNameEl.textContent = `${file.name} (${sizeKb} KB)`;
            };

            input.addEventListener("change", () => showFile(input.files));
            zone.addEventListener("dragover", (e) => {
                e.preventDefault();
                zone.classList.add("is-dragover");
            });
            zone.addEventListener("dragleave", () => zone.classList.remove("is-dragover"));
            zone.addEventListener("drop", (e) => {
                e.preventDefault();
                zone.classList.remove("is-dragover");
                if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
                    input.files = e.dataTransfer.files;
                    showFile(input.files);
                }
            });
        });
    }

    function initSubmitFeedback() {
        document.querySelectorAll("form[data-geo-loading-form]").forEach((form) => {
            form.addEventListener("submit", () => {
                const submitBtn = form.querySelector('button[type="submit"]');
                if (!submitBtn) return;
                submitBtn.disabled = true;
                submitBtn.classList.add("opacity-75", "cursor-wait");
                const label = submitBtn.querySelector("[data-submit-label]");
                if (label && submitBtn.dataset.loadingText) {
                    label.textContent = submitBtn.dataset.loadingText;
                }
            });
        });
    }

    function initFocusableErrorSummaries() {
        const summary = document.querySelector("[data-error-summary]");
        if (summary) {
            summary.focus();
        }
    }

    function initModals() {
        const openModal = (modal, trigger) => {
            if (!modal) return;
            modal._returnFocusTo = trigger || null;
            modal.classList.remove("hidden");
            modal.classList.add("flex");
            document.body.classList.add("overflow-hidden");
            const firstFocusable = modal.querySelector("[data-geo-close-modal], button:not(:disabled)");
            if (firstFocusable) firstFocusable.focus();
        };

        const closeModal = (modal) => {
            if (!modal) return;
            modal.classList.add("hidden");
            modal.classList.remove("flex");
            document.body.classList.remove("overflow-hidden");
            if (modal._returnFocusTo && typeof modal._returnFocusTo.focus === "function") {
                modal._returnFocusTo.focus();
            }
        };

        document.querySelectorAll("[data-geo-open-modal]").forEach((trigger) => {
            trigger.addEventListener("click", () => {
                const targetId = trigger.dataset.geoOpenModal;
                openModal(document.getElementById(targetId), trigger);
            });
        });

        document.querySelectorAll("[data-geo-modal]").forEach((modal) => {
            modal.querySelectorAll("[data-geo-close-modal]").forEach((btn) => {
                btn.addEventListener("click", () => closeModal(modal));
            });
            modal.addEventListener("click", (event) => {
                if (event.target === modal) {
                    closeModal(modal);
                }
            });
        });

        document.addEventListener("keydown", (event) => {
            if (event.key !== "Escape") return;
            document.querySelectorAll("[data-geo-modal].flex").forEach((modal) => {
                closeModal(modal);
            });
        });
    }

    function initVigorMapModal() {
        const modal = document.querySelector("[data-vigor-modal]");
        if (!modal || typeof L === "undefined") return;

        const tilesUrl = modal.dataset.opticalTilesUrl;
        const mapEl = modal.querySelector("[data-vigor-modal-map]");
        if (!tilesUrl || !mapEl) return;

        const subtitleEl = modal.querySelector("[data-vigor-modal-subtitle]");
        const indexSelect = modal.querySelector("[data-vigor-modal-index]");
        const opacityInput = modal.querySelector("[data-vigor-modal-opacity]");
        const opacityLabel = modal.querySelector("[data-vigor-modal-opacity-label]");
        const statusEl = modal.querySelector("[data-vigor-modal-status]");
        const legendEl = modal.querySelector("[data-vigor-modal-legend]");
        const indexLabelEl = modal.querySelector("[data-vigor-modal-index-label]");
        const minEl = modal.querySelector("[data-vigor-modal-min]");
        const maxEl = modal.querySelector("[data-vigor-modal-max]");
        const gradientEl = modal.querySelector("[data-vigor-modal-gradient]");
        const sceneEl = modal.querySelector("[data-vigor-modal-scene]");

        let modalMap = null;
        let plotsLayer = null;
        let opticalLayer = null;
        let currentDate = "";
        let activeRequestId = 0;

        function currentOpacity() {
            const raw = opacityInput ? Number(opacityInput.value) : 85;
            return Math.max(0.2, Math.min(1, (Number.isFinite(raw) ? raw : 85) / 100));
        }

        function setStatus(text, isError) {
            if (!statusEl) return;
            statusEl.textContent = text || "";
            statusEl.classList.toggle("text-[#B91C1C]", Boolean(isError));
            statusEl.classList.toggle("text-[#5B665D]", !isError);
        }

        function ensureModalMap() {
            if (modalMap) return;
            const { defaultLayer, baseMaps } = createBaseLayers(true);
            modalMap = L.map(mapEl, { layers: [defaultLayer] });
            L.control.layers(baseMaps, null, { position: "topright" }).addTo(modalMap);
            const plotsData = parseJsonScript(modal.dataset.plotsId);
            plotsLayer = addPlotLayer(modalMap, plotsData, {
                fillOpacity: 0,
                weight: 2.2,
                color: "#ffffff",
                opacity: 0.95,
            });
            if (plotsLayer) {
                fitMapToLayers(modalMap, [plotsLayer]);
            }
        }

        async function loadModalTiles() {
            if (!currentDate) return;
            const selectedIndex = indexSelect ? indexSelect.value : "ndvi";
            activeRequestId += 1;
            const requestId = activeRequestId;
            setStatus("Carregando mapa...", false);

            try {
                const { ok, aborted, payload } = await fetchOpticalTileLayer(
                    tilesUrl,
                    currentDate,
                    selectedIndex,
                    () => requestId !== activeRequestId
                );
                if (aborted || requestId !== activeRequestId) return;
                if (!ok) {
                    if (opticalLayer && modalMap && modalMap.hasLayer(opticalLayer)) {
                        modalMap.removeLayer(opticalLayer);
                    }
                    if (legendEl) legendEl.classList.add("hidden");
                    setStatus(payload.error || "Não foi possível carregar o mapa.", true);
                    return;
                }
                if (opticalLayer && modalMap && modalMap.hasLayer(opticalLayer)) {
                    modalMap.removeLayer(opticalLayer);
                }
                opticalLayer = L.tileLayer(payload.tile_url, {
                    opacity: currentOpacity(),
                    maxZoom: 18,
                    attribution: "Sentinel-2 · Google Earth Engine",
                }).addTo(modalMap);
                applyOpticalLegend(
                    { legendEl, indexLabelEl, minEl, maxEl, gradientEl, sceneEl },
                    payload
                );
                setStatus("", false);
            } catch (_err) {
                if (requestId !== activeRequestId) return;
                setStatus("Erro de rede ao carregar camada óptica.", true);
            }
        }

        function closeVigorModal() {
            modal.classList.add("hidden");
            modal.classList.remove("flex");
            document.body.classList.remove("overflow-hidden");
        }

        modal.querySelectorAll("[data-vigor-modal-close]").forEach((btn) => {
            btn.addEventListener("click", closeVigorModal);
        });
        modal.addEventListener("click", (event) => {
            if (event.target === modal) closeVigorModal();
        });
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && !modal.classList.contains("hidden")) {
                closeVigorModal();
            }
        });

        if (indexSelect) {
            indexSelect.addEventListener("change", () => loadModalTiles());
        }
        if (opacityInput) {
            opacityInput.addEventListener("input", () => {
                const pct = Math.round(currentOpacity() * 100);
                if (opacityLabel) opacityLabel.textContent = `${pct}%`;
                if (opticalLayer) opticalLayer.setOpacity(currentOpacity());
            });
        }

        document.addEventListener("geomonitoring:open-vigor-modal", (event) => {
            const detail = event.detail || {};
            if (!detail.date) return;
            currentDate = detail.date;
            if (indexSelect && detail.index) {
                indexSelect.value = detail.index;
            }
            if (subtitleEl) {
                const parts = [`Data: ${detail.label || detail.date}`];
                if (detail.ndvi !== null && detail.ndvi !== undefined) {
                    parts.push(`NDVI ${Number(detail.ndvi).toFixed(2)}`);
                }
                if (detail.valid_pixel_pct !== null && detail.valid_pixel_pct !== undefined) {
                    parts.push(`${Math.round(Number(detail.valid_pixel_pct))}% limpo`);
                }
                subtitleEl.textContent = parts.join(" · ");
            }
            modal.classList.remove("hidden");
            modal.classList.add("flex");
            document.body.classList.add("overflow-hidden");
            ensureModalMap();
            window.requestAnimationFrame(() => {
                if (modalMap) {
                    modalMap.invalidateSize();
                    if (plotsLayer) fitMapToLayers(modalMap, [plotsLayer]);
                }
                loadModalTiles();
            });
        });
    }

    document.addEventListener("DOMContentLoaded", () => {
        initDisplayMaps();
        initVigorMapModal();
        initFarmPointPicker();
        initPolygonDrawMaps();
        initPlotModeTabs();
        initDropzones();
        initSubmitFeedback();
        initFocusableErrorSummaries();
        initModals();
    });
})();
