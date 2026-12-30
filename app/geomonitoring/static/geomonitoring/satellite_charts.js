(function () {
    "use strict";

    function readJsonScript(id) {
        var el = document.getElementById(id);
        if (!el) return null;
        try {
            return JSON.parse(el.textContent);
        } catch (_err) {
            return null;
        }
    }

    function chartThemeTokens() {
        var styles = window.getComputedStyle(document.documentElement);
        var isDark = document.documentElement.classList.contains("dark");
        return {
            legend: styles.getPropertyValue("--sc-ink-muted").trim() || (isDark ? "#9AA49E" : "#465349"),
            ticks: styles.getPropertyValue("--sc-ink-subtle").trim() || (isDark ? "#6F7A74" : "#78837A"),
            grid: isDark ? "rgba(255, 255, 255, 0.055)" : "#EFF1EC",
            tooltipBg: isDark ? "#202624" : "#17211A",
            tooltipBorder: isDark ? "#39443E" : "rgba(255, 255, 255, 0.08)",
        };
    }

    function baseChartOptions(yLabel, suggestedMin, suggestedMax) {
        var fontFamily = '"Hanken Grotesk", system-ui, -apple-system, sans-serif';
        var tokens = chartThemeTokens();
        return {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: "index", intersect: false },
            plugins: {
                legend: {
                    position: "top",
                    align: "end",
                    labels: {
                        boxWidth: 8,
                        boxHeight: 8,
                        padding: 14,
                        usePointStyle: true,
                        pointStyle: "circle",
                        color: tokens.legend,
                        font: { family: fontFamily, size: 11, weight: "500" },
                    },
                },
                tooltip: {
                    backgroundColor: tokens.tooltipBg,
                    titleColor: "#F6F7F4",
                    bodyColor: "#DCE3DD",
                    borderColor: tokens.tooltipBorder,
                    borderWidth: 1,
                    padding: 10,
                    cornerRadius: 6,
                    titleFont: { family: fontFamily, size: 11.5, weight: "600" },
                    bodyFont: { family: fontFamily, size: 11.5, weight: "400" },
                },
            },
            scales: {
                x: {
                    border: { display: false },
                    grid: { display: false },
                    ticks: { color: tokens.ticks, font: { family: fontFamily, size: 11 }, maxRotation: 0 },
                },
                y: {
                    border: { display: false },
                    suggestedMin: suggestedMin,
                    suggestedMax: suggestedMax,
                    title: {
                        display: Boolean(yLabel),
                        text: yLabel || "",
                        color: tokens.ticks,
                        font: { family: fontFamily, size: 11, weight: "500" },
                    },
                    grid: { color: tokens.grid },
                    ticks: { color: tokens.ticks, font: { family: fontFamily, size: 11 } },
                },
            },
        };
    }

    function initPlotSatelliteCharts() {
        var canvas = document.getElementById("plot-satellite-chart");
        if (!canvas || typeof window.Chart === "undefined") return;

        var optical = readJsonScript("optical-chart-payload") || { labels: [] };
        var sar = readJsonScript("sar-chart-payload") || { ascending: [], descending: [] };
        var emptyState = document.getElementById("plot-chart-empty");
        var defaultEmptyText = emptyState ? emptyState.textContent : "";
        var chartNote = document.getElementById("plot-chart-note");
        var chartInstance = null;
        var currentMode = "vigor";
        var currentRangeDays = 180;

        function computeCutoffIso(days) {
            var baseStr = optical.today;
            var baseDate;
            if (baseStr && /^\d{4}-\d{2}-\d{2}$/.test(baseStr)) {
                var parts = baseStr.split("-");
                baseDate = new Date(Date.UTC(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2])));
            } else {
                var now = new Date();
                baseDate = new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()));
            }
            baseDate.setUTCDate(baseDate.getUTCDate() - Number(days));
            return baseDate.toISOString().slice(0, 10);
        }

        function filterOptical(days) {
            var dates = optical.dates || [];
            if (!dates.length) return optical;
            var cutoff = computeCutoffIso(days);
            var indices = [];
            for (var i = 0; i < dates.length; i += 1) {
                if (dates[i] >= cutoff) indices.push(i);
            }
            var pick = function (arr) {
                if (!arr) return [];
                return indices.map(function (idx) { return arr[idx]; });
            };
            return {
                today: optical.today,
                labels: pick(optical.labels),
                dates: pick(optical.dates),
                window_ranges: pick(optical.window_ranges),
                stages: pick(optical.stages),
                valid_pixel_pct: pick(optical.valid_pixel_pct),
                ndvi: pick(optical.ndvi),
                ndre: pick(optical.ndre),
                evi: pick(optical.evi),
                ndmi: pick(optical.ndmi),
                bsi: pick(optical.bsi),
                ndvi_p10: pick(optical.ndvi_p10),
                ndvi_p90: pick(optical.ndvi_p90),
            };
        }

        function filterSar(days) {
            var cutoff = computeCutoffIso(days);
            var byDate = function (pt) { return pt && pt.date && pt.date >= cutoff; };
            return {
                ascending: (sar.ascending || []).filter(byDate),
                descending: (sar.descending || []).filter(byDate),
            };
        }

        function setChartNote(text) {
            if (!chartNote) return;
            if (!text) {
                chartNote.textContent = "";
                chartNote.classList.add("hidden");
                return;
            }
            chartNote.textContent = text;
            chartNote.classList.remove("hidden");
        }

        function createReferenceBandPlugin(band) {
            return {
                id: "geoReferenceBand",
                beforeDatasetsDraw: function (chart) {
                    if (!band || !chart.scales || !chart.scales.y || !chart.chartArea) return;
                    var ctx = chart.ctx;
                    var area = chart.chartArea;
                    var yScale = chart.scales.y;
                    ctx.save();
                    if (band.min !== undefined && band.max !== undefined) {
                        var yTop = yScale.getPixelForValue(band.max);
                        var yBottom = yScale.getPixelForValue(band.min);
                        var top = Math.max(area.top, Math.min(yTop, yBottom));
                        var bottom = Math.min(area.bottom, Math.max(yTop, yBottom));
                        if (bottom > top) {
                            ctx.fillStyle = band.fill || "rgba(30, 107, 60, 0.06)";
                            ctx.fillRect(area.left, top, area.right - area.left, bottom - top);
                            if (band.label) {
                                ctx.fillStyle = band.labelColor || "#1E6B3C";
                                ctx.font = "500 10px sans-serif";
                                ctx.textAlign = "right";
                                ctx.fillText(band.label, area.right - 8, top + 12);
                            }
                        }
                    }
                    if (band.lineValue !== undefined) {
                        var yLine = yScale.getPixelForValue(band.lineValue);
                        if (yLine >= area.top && yLine <= area.bottom) {
                            ctx.strokeStyle = band.lineColor || "#CBD5E1";
                            ctx.lineWidth = 1;
                            ctx.setLineDash([4, 4]);
                            ctx.beginPath();
                            ctx.moveTo(area.left, yLine);
                            ctx.lineTo(area.right, yLine);
                            ctx.stroke();
                            if (band.lineLabel) {
                                ctx.fillStyle = "#647166";
                                ctx.font = "500 10px sans-serif";
                                ctx.textAlign = "right";
                                ctx.fillText(band.lineLabel, area.right - 8, yLine - 5);
                            }
                        }
                    }
                    ctx.restore();
                },
            };
        }

        function opticalTooltipCallbacks(sourceOptical, singlePointIndex) {
            return {
                afterBody: function (items) {
                    if (!items.length) return [];
                    var idx = singlePointIndex !== undefined ? singlePointIndex : items[0].dataIndex;
                    var lines = [];
                    var stage = sourceOptical.stages && sourceOptical.stages[idx];
                    if (stage) lines.push("Estágio: " + stage);
                    var pct = sourceOptical.valid_pixel_pct && sourceOptical.valid_pixel_pct[idx];
                    if (pct !== null && pct !== undefined) {
                        lines.push("Céu: " + Math.round(pct) + "% limpo");
                    }
                    var range = sourceOptical.window_ranges && sourceOptical.window_ranges[idx];
                    if (range) lines.push("Período analisado: " + range);
                    return lines;
                },
            };
        }

        function buildOpticalConfig(mode) {
            var scoped = filterOptical(currentRangeDays);
            var labels = scoped.labels || [];
            if (!labels.length) {
                return { config: null, note: "", hasAnyData: Boolean((optical.labels || []).length) };
            }

            var isSingle = labels.length === 1;
            var isMoisture = mode === "moisture";
            var options = baseChartOptions(
                isMoisture ? "Índice (-1 a 1)" : "Índice espectral",
                isMoisture ? -0.5 : 0,
                isMoisture ? 0.8 : 1
            );
            options.plugins.tooltip.callbacks = opticalTooltipCallbacks(
                scoped,
                isSingle ? 0 : undefined
            );
            options.onHover = function (event, elements) {
                var target = event && event.native ? event.native.target : null;
                if (target) {
                    target.style.cursor = elements && elements.length ? "pointer" : "default";
                }
            };
            options.onClick = function (_event, elements, chart) {
                if (!elements || !elements.length) return;
                var el = elements[0];
                var idx = isSingle ? 0 : el.index;
                var clickedDate = scoped.dates && scoped.dates[idx];
                if (!clickedDate) return;

                var indexName = isMoisture ? "ndmi" : "ndvi";
                if (isSingle && isMoisture) {
                    indexName = el.index === 1 ? "bsi" : "ndmi";
                } else if (chart && chart.data && chart.data.datasets && chart.data.datasets[el.datasetIndex]) {
                    var dsLabel = String(chart.data.datasets[el.datasetIndex].label || "").toLowerCase();
                    if (dsLabel.indexOf("ndmi") !== -1) indexName = "ndmi";
                    else if (dsLabel.indexOf("bsi") !== -1) indexName = "bsi";
                    else if (dsLabel.indexOf("ndre") !== -1) indexName = "ndre";
                    else if (dsLabel.indexOf("evi") !== -1) indexName = "evi";
                }

                document.dispatchEvent(
                    new CustomEvent("geomonitoring:open-vigor-modal", {
                        detail: {
                            date: clickedDate,
                            label: (scoped.labels && scoped.labels[idx]) || clickedDate,
                            index: indexName,
                            ndvi: scoped.ndvi ? scoped.ndvi[idx] : null,
                            valid_pixel_pct: scoped.valid_pixel_pct ? scoped.valid_pixel_pct[idx] : null,
                        },
                    })
                );
            };

            if (isSingle) {
                var singleDate = labels[0];
                var singleRange = scoped.window_ranges && scoped.window_ranges[0];
                var note =
                    "Apenas 1 leitura óptica limpa no período (" +
                    singleDate +
                    (singleRange ? ", média de " + singleRange : "") +
                    ") — as demais datas tiveram nuvens. Veja a aba Radar SAR para acompanhar sem nuvens.";

                if (isMoisture) {
                    return {
                        note: note,
                        config: {
                            type: "bar",
                            data: {
                                labels: ["NDMI (Umidade)", "BSI (Solo exposto)"],
                                datasets: [
                                    {
                                        label: "Leitura em " + singleDate,
                                        data: [
                                            scoped.ndmi ? scoped.ndmi[0] : null,
                                            scoped.bsi ? scoped.bsi[0] : null,
                                        ],
                                        backgroundColor: ["#0284C7", "#D97706"],
                                        borderRadius: 6,
                                        maxBarThickness: 56,
                                    },
                                ],
                            },
                            options: options,
                            plugins: [
                                createReferenceBandPlugin({
                                    lineValue: 0,
                                    lineColor: "#CBD5E1",
                                    lineLabel: "Limite umidade / solo exposto (0,00)",
                                }),
                            ],
                        },
                    };
                }

                return {
                    note: note,
                    config: {
                        type: "bar",
                        data: {
                            labels: ["NDVI (Vigor)", "NDRE (Clorofila)", "EVI (Dossel)"],
                            datasets: [
                                {
                                    label: "Leitura em " + singleDate,
                                    data: [
                                        scoped.ndvi ? scoped.ndvi[0] : null,
                                        scoped.ndre ? scoped.ndre[0] : null,
                                        scoped.evi ? scoped.evi[0] : null,
                                    ],
                                    backgroundColor: ["#15803D", "#0F766E", "#2563EB"],
                                    borderRadius: 6,
                                    maxBarThickness: 56,
                                },
                            ],
                        },
                        options: options,
                        plugins: [
                            createReferenceBandPlugin({
                                min: 0.6,
                                max: 0.85,
                                fill: "rgba(30, 107, 60, 0.07)",
                                label: "Faixa produtiva soja (NDVI 0,60–0,85)",
                            }),
                        ],
                    },
                };
            }

            if (isMoisture) {
                return {
                    note: "NDMI positivo indica vegetação úmida e hidratada; BSI positivo indica solo exposto ou recém-plantado.",
                    config: {
                        type: "line",
                        data: {
                            labels: labels,
                            datasets: [
                                {
                                    label: "NDMI (Umidade)",
                                    data: scoped.ndmi || [],
                                    borderColor: "#0284C7",
                                    backgroundColor: "rgba(2, 132, 199, 0.08)",
                                    borderWidth: 2,
                                    tension: 0.25,
                                    pointRadius: 3,
                                    pointHoverRadius: 5,
                                    fill: true,
                                    spanGaps: true,
                                },
                                {
                                    label: "BSI (Solo exposto)",
                                    data: scoped.bsi || [],
                                    borderColor: "#D97706",
                                    borderDash: [5, 4],
                                    borderWidth: 2,
                                    tension: 0.25,
                                    pointRadius: 3,
                                    pointHoverRadius: 5,
                                    fill: false,
                                    spanGaps: true,
                                },
                            ],
                        },
                        options: options,
                        plugins: [
                            createReferenceBandPlugin({
                                lineValue: 0,
                                lineColor: "#CBD5E1",
                                lineLabel: "Zero (solo exposto / umidade neutra)",
                            }),
                        ],
                    },
                };
            }

            return {
                note: "",
                config: {
                    type: "line",
                    data: {
                        labels: labels,
                        datasets: [
                            {
                                label: "NDVI",
                                data: scoped.ndvi || [],
                                borderColor: "#15803D",
                                backgroundColor: "rgba(21, 128, 61, 0.08)",
                                borderWidth: 2.2,
                                tension: 0.25,
                                pointRadius: 3,
                                pointHoverRadius: 5,
                                fill: true,
                                spanGaps: true,
                            },
                            {
                                label: "NDRE",
                                data: scoped.ndre || [],
                                borderColor: "#0F766E",
                                borderDash: [5, 4],
                                borderWidth: 1.8,
                                tension: 0.25,
                                pointRadius: 2.5,
                                fill: false,
                                spanGaps: true,
                            },
                            {
                                label: "EVI",
                                data: scoped.evi || [],
                                borderColor: "#2563EB",
                                borderDash: [2, 3],
                                borderWidth: 1.8,
                                tension: 0.25,
                                pointRadius: 2.5,
                                fill: false,
                                spanGaps: true,
                            },
                        ],
                    },
                    options: options,
                    plugins: [
                        createReferenceBandPlugin({
                            min: 0.6,
                            max: 0.85,
                            fill: "rgba(30, 107, 60, 0.06)",
                            label: "Faixa produtiva soja (NDVI 0,60–0,85)",
                        }),
                    ],
                },
            };
        }

        function buildSarConfig() {
            var scopedSar = filterSar(currentRangeDays);
            var asc = scopedSar.ascending || [];
            var desc = scopedSar.descending || [];
            if (!asc.length && !desc.length) {
                var totalSar = (sar.ascending || []).length + (sar.descending || []).length;
                return { config: null, note: "", hasAnyData: totalSar > 0 };
            }

            var dateMap = {};
            asc.forEach(function (pt) {
                dateMap[pt.date] = dateMap[pt.date] || { label: pt.label };
                dateMap[pt.date].asc = pt.vh_db;
                dateMap[pt.date].ascVv = pt.vv_db;
                dateMap[pt.date].orbitAsc = pt.orbit;
            });
            desc.forEach(function (pt) {
                dateMap[pt.date] = dateMap[pt.date] || { label: pt.label };
                dateMap[pt.date].desc = pt.vh_db;
                dateMap[pt.date].descVv = pt.vv_db;
                dateMap[pt.date].orbitDesc = pt.orbit;
            });

            var sortedDates = Object.keys(dateMap).sort();
            var labels = sortedDates.map(function (d) { return dateMap[d].label; });
            var ascSeries = sortedDates.map(function (d) {
                return dateMap[d].asc !== undefined ? dateMap[d].asc : null;
            });
            var descSeries = sortedDates.map(function (d) {
                return dateMap[d].desc !== undefined ? dateMap[d].desc : null;
            });
            var pointRadius = labels.length === 1 ? 6 : 3.5;

            var options = baseChartOptions("Retroespalhamento VH (dB)", -26, -6);
            options.plugins.tooltip.callbacks = {
                afterBody: function (items) {
                    if (!items.length) return [];
                    var dateKey = sortedDates[items[0].dataIndex];
                    var entry = dateMap[dateKey];
                    if (!entry) return [];
                    var lines = [];
                    if (entry.ascVv !== undefined && entry.ascVv !== null) {
                        lines.push("VV Ascendente: " + entry.ascVv.toFixed(1) + " dB");
                    }
                    if (entry.descVv !== undefined && entry.descVv !== null) {
                        lines.push("VV Descendente: " + entry.descVv.toFixed(1) + " dB");
                    }
                    return lines;
                },
            };

            return {
                note: "Radar Sentinel-1 atravessa nuvens (passa a cada ~12 dias). VH próximo de -10 dB indica dossel denso; próximo de -22 dB indica solo limpo.",
                config: {
                    type: "line",
                    data: {
                        labels: labels,
                        datasets: [
                            {
                                label: "VH Ascendente (dB)",
                                data: ascSeries,
                                borderColor: "#1D4ED8",
                                borderWidth: 2,
                                tension: 0.2,
                                pointRadius: pointRadius,
                                pointHoverRadius: pointRadius + 2,
                                spanGaps: true,
                            },
                            {
                                label: "VH Descendente (dB)",
                                data: descSeries,
                                borderColor: "#7C3AED",
                                borderDash: [5, 4],
                                borderWidth: 2,
                                tension: 0.2,
                                pointRadius: pointRadius,
                                pointHoverRadius: pointRadius + 2,
                                spanGaps: true,
                            },
                        ],
                    },
                    options: options,
                    plugins: [
                        createReferenceBandPlugin({
                            min: -16,
                            max: -10,
                            fill: "rgba(29, 78, 216, 0.05)",
                            label: "Estrutura / dossel fechado (-16 a -10 dB)",
                            labelColor: "#1D4ED8",
                        }),
                    ],
                },
            };
        }

        function renderCurrent() {
            var built = currentMode === "sar" ? buildSarConfig() : buildOpticalConfig(currentMode);
            if (chartInstance) {
                chartInstance.destroy();
                chartInstance = null;
            }
            if (!built || !built.config) {
                canvas.classList.add("hidden");
                if (emptyState) {
                    emptyState.textContent = built && built.hasAnyData
                        ? "Nenhuma leitura nos últimos " +
                          currentRangeDays +
                          " dias. Amplie o período para 90d ou 180d."
                        : defaultEmptyText;
                    emptyState.classList.remove("hidden");
                }
                setChartNote("");
                return;
            }
            canvas.classList.remove("hidden");
            if (emptyState) emptyState.classList.add("hidden");
            setChartNote(built.note || "");
            chartInstance = new window.Chart(canvas.getContext("2d"), built.config);
        }

        var tabButtons = document.querySelectorAll("[data-sat-tab]");
        tabButtons.forEach(function (btn) {
            btn.addEventListener("click", function () {
                currentMode = btn.getAttribute("data-sat-tab") || "vigor";
                tabButtons.forEach(function (other) {
                    var active = other === btn;
                    other.setAttribute("aria-selected", active ? "true" : "false");
                    other.classList.toggle("bg-surface", active);
                    other.classList.toggle("text-ink", active);
                    other.classList.toggle("font-semibold", active);
                    other.classList.toggle("shadow-sm", active);
                    other.classList.toggle("text-ink-muted", !active);
                    other.classList.toggle("font-medium", !active);
                });
                renderCurrent();
            });
        });

        var rangeButtons = document.querySelectorAll("[data-sat-range]");
        rangeButtons.forEach(function (btn) {
            btn.addEventListener("click", function () {
                currentRangeDays = Number(btn.getAttribute("data-sat-range") || 180);
                rangeButtons.forEach(function (other) {
                    var active = other === btn;
                    other.setAttribute("aria-pressed", active ? "true" : "false");
                    other.classList.toggle("bg-surface", active);
                    other.classList.toggle("text-ink", active);
                    other.classList.toggle("font-semibold", active);
                    other.classList.toggle("shadow-sm", active);
                    other.classList.toggle("text-ink-muted", !active);
                    other.classList.toggle("font-medium", !active);
                });
                renderCurrent();
            });
        });

        renderCurrent();
    }

    function initSeasonComparison() {
        var triggerBtn = document.getElementById("compare-seasons-btn");
        if (!triggerBtn) return;

        var url = triggerBtn.getAttribute("data-url");
        var defaultLabel = triggerBtn.getAttribute("data-default-label") || "Comparar safras anteriores";
        var loadingLabel = triggerBtn.getAttribute("data-loading-label") || "Processando safras...";
        var btnIcon = document.getElementById("compare-seasons-icon");
        var btnLabel = document.getElementById("compare-seasons-label");
        var bannerBox = document.getElementById("season-comparison-banner");
        var seasonsSelect = document.getElementById("compare-seasons-count");
        var startInput = document.getElementById("compare-season-start");
        var endInput = document.getElementById("compare-season-end");
        var statusBox = document.getElementById("season-comparison-status");
        var resultsBox = document.getElementById("season-comparison-results");
        var tbody = document.getElementById("season-comparison-tbody");
        var canvas = document.getElementById("season-comparison-chart");
        var chart = null;

        var palette = [
            { color: "#15803D", dash: [5, 4], width: 2.4 },
            { color: "#2563EB", dash: [6, 4], width: 1.8 },
            { color: "#D97706", dash: [4, 3], width: 1.8 },
            { color: "#64748B", dash: [2, 3], width: 1.6 },
            { color: "#7C3AED", dash: [8, 3, 2, 3], width: 1.6 },
            { color: "#0F766E", dash: [5, 3], width: 1.8 },
            { color: "#DC2626", dash: [3, 3], width: 1.6 },
            { color: "#0284C7", dash: [7, 4], width: 1.8 },
        ];

        function toMonthDay(raw, fallback) {
            var val = (raw || "").trim();
            if (/^\d{4}-\d{2}-\d{2}$/.test(val)) return val.slice(5, 10);
            if (/^\d{2}-\d{2}$/.test(val)) return val;
            return fallback;
        }

        function setLoadingState(isLoading) {
            triggerBtn.disabled = Boolean(isLoading);
            if (seasonsSelect) seasonsSelect.disabled = Boolean(isLoading);
            if (startInput) startInput.disabled = Boolean(isLoading);
            if (endInput) endInput.disabled = Boolean(isLoading);
            if (btnLabel) {
                btnLabel.textContent = isLoading ? loadingLabel : defaultLabel;
            }
            if (btnIcon) {
                btnIcon.className = isLoading
                    ? "fa-solid fa-spinner fa-spin text-[11px]"
                    : "fa-solid fa-layer-group text-[11px]";
            }
        }

        function setBanner(message, kind) {
            if (!bannerBox) return;
            if (!message) {
                bannerBox.className = "mb-3 hidden";
                bannerBox.innerHTML = "";
                return;
            }
            var iconHtml =
                kind === "error"
                    ? '<i class="fa-solid fa-circle-exclamation shrink-0 text-[11px] text-[#C8372D]" aria-hidden="true"></i>'
                    : '<i class="fa-solid fa-circle-notch fa-spin shrink-0 text-[11px] text-[#B45309]" aria-hidden="true"></i>';
            bannerBox.className =
                kind === "error"
                    ? "mb-3 flex items-center gap-2.5 border-l-2 border-danger bg-danger-bg px-3.5 py-2.5 text-[12px] text-danger"
                    : "mb-3 flex items-center gap-2.5 border-l-2 border-warning bg-warning-bg px-3.5 py-2.5 text-[12px] text-warning";
            var span = document.createElement("span");
            span.textContent = message;
            bannerBox.innerHTML = iconHtml;
            bannerBox.appendChild(span);
        }

        function setStatus(message, isError) {
            if (!statusBox) return;
            statusBox.textContent = message || "";
            statusBox.className = isError
                ? "text-[12px] text-danger"
                : "text-[12px] text-ink-subtle";
        }

        function hasUsableSeasonPoints(seasons) {
            return (seasons || []).some(function (season) {
                return (season.points || []).some(function (pt) {
                    return pt && pt.ndvi !== null && pt.ndvi !== undefined;
                });
            });
        }

        function renderComparison(data) {
            var seasons = (data && data.seasons) || [];
            if (!seasons.length || !hasUsableSeasonPoints(seasons)) {
                if (chart) {
                    chart.destroy();
                    chart = null;
                }
                setStatus("Nenhuma observação disponível para a janela selecionada.", false);
                if (resultsBox) resultsBox.classList.add("hidden");
                return;
            }

            setStatus("", false);
            if (resultsBox) resultsBox.classList.remove("hidden");

            if (tbody) {
                tbody.innerHTML = "";
                seasons.forEach(function (season, idx) {
                    var tr = document.createElement("tr");
                    tr.className = "border-b border-line transition hover:bg-elevated last:border-0";
                    var style = palette[idx % palette.length];
                    tr.innerHTML =
                        '<td class="py-2.5 pr-4 text-left font-medium text-ink"><span class="inline-flex items-center gap-2"><span class="inline-block h-2 w-2 shrink-0 rounded-full" style="background:' +
                        style.color +
                        '"></span><span>' +
                        season.label +
                        "</span></span></td>" +
                        '<td class="py-2.5 px-4 text-right tabular-nums text-ink-muted">' +
                        (season.peak_ndvi !== null ? season.peak_ndvi.toFixed(2) : "—") +
                        "</td>" +
                        '<td class="py-2.5 px-4 text-right tabular-nums text-ink-muted">' +
                        (season.mean_ndvi !== null ? season.mean_ndvi.toFixed(2) : "—") +
                        "</td>" +
                        '<td class="py-2.5 pl-4 text-right tabular-nums text-ink-subtle">' +
                        season.usable_observations +
                        "</td>";
                    tbody.appendChild(tr);
                });
            }

            if (canvas && typeof window.Chart !== "undefined") {
                var datasets = seasons.map(function (season, idx) {
                    var style = palette[idx % palette.length];
                    return {
                        label: season.label,
                        data: (season.points || [])
                            .filter(function (pt) {
                                return pt && pt.ndvi !== null && pt.ndvi !== undefined;
                            })
                            .map(function (pt) {
                                return { x: pt.day_of_season, y: pt.ndvi };
                            }),
                        borderColor: style.color,
                        borderDash: style.dash,
                        borderWidth: style.width,
                        tension: 0.25,
                        pointRadius: 2.5,
                        spanGaps: true,
                    };
                });

                if (chart) chart.destroy();
                var opts = baseChartOptions("NDVI médio", 0, 1);
                var tokens = chartThemeTokens();
                opts.scales.x = {
                    type: "linear",
                    min: 0,
                    border: { display: false },
                    title: {
                        display: true,
                        text: "Dias desde o início da janela",
                        color: tokens.ticks,
                        font: { size: 11 },
                    },
                    grid: { color: tokens.grid },
                    ticks: {
                        color: tokens.ticks,
                        font: { size: 11 },
                        precision: 0,
                    },
                };
                chart = new window.Chart(canvas.getContext("2d"), {
                    type: "line",
                    data: { datasets: datasets },
                    options: opts,
                });
            }
        }

        var pollTimerId = null;

        function pollTaskStatus(statusUrl, attempt) {
            if (attempt >= 240) {
                setLoadingState(false);
                setBanner(
                    "Tempo limite excedido ao aguardar o processamento em segundo plano. Você pode tentar novamente.",
                    "error"
                );
                setStatus("", false);
                return;
            }

            fetch(statusUrl, {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
            })
                .then(function (resp) {
                    return resp.json().then(function (body) {
                        return { ok: resp.ok, body: body };
                    });
                })
                .then(function (res) {
                    if (!res.ok) {
                        throw new Error((res.body && res.body.error) || "Falha ao consultar tarefa.");
                    }
                    var body = res.body || {};
                    if (body.status === "SUCCESS") {
                        setLoadingState(false);
                        setBanner("", "");
                        renderComparison(body.result || {});
                        return;
                    }
                    if (body.status === "FAILURE") {
                        throw new Error(body.error || "Falha ao comparar safras anteriores.");
                    }
                    setLoadingState(true);
                    setBanner(
                        "Processando séries históricas em segundo plano (Earth Engine). Você pode recarregar ou navegar sem perder o andamento.",
                        "running"
                    );
                    setStatus("", false);
                    pollTimerId = window.setTimeout(function () {
                        pollTaskStatus(statusUrl, attempt + 1);
                    }, 2500);
                })
                .catch(function (err) {
                    setLoadingState(false);
                    var msg = err.message || "Falha ao carregar safras anteriores.";
                    setBanner(msg, "error");
                    setStatus("", false);
                });
        }

        window.addEventListener("beforeunload", function () {
            if (pollTimerId !== null) {
                window.clearTimeout(pollTimerId);
                pollTimerId = null;
            }
        });

        function applySelectDefaults(seasonsVal, startVal, endVal) {
            if (seasonsSelect && seasonsVal) seasonsSelect.value = seasonsVal;
            if (startInput && startVal) startInput.value = startVal;
            if (endInput && endVal) endInput.value = endVal;
        }

        triggerBtn.addEventListener("click", function () {
            if (!url) return;
            if (pollTimerId !== null) {
                window.clearTimeout(pollTimerId);
                pollTimerId = null;
            }
            var params = new URLSearchParams({
                seasons_back: seasonsSelect ? seasonsSelect.value : "5",
                season_start: toMonthDay(startInput ? startInput.value : "", "09-01"),
                season_end: toMonthDay(endInput ? endInput.value : "", "04-30"),
            });

            setLoadingState(true);
            setBanner("Consultando séries históricas...", "running");
            setStatus("", false);

            fetch(url + "?" + params.toString(), {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
            })
                .then(function (resp) {
                    return resp.json().then(function (body) {
                        return { ok: resp.ok, status: resp.status, body: body };
                    });
                })
                .then(function (res) {
                    if (!res.ok) {
                        throw new Error(res.body && res.body.error ? res.body.error : "Erro ao comparar safras.");
                    }
                    var body = res.body || {};
                    if (res.status === 202 || (body.status_url && body.status !== "SUCCESS")) {
                        applySelectDefaults(
                            body.seasons_back ? String(body.seasons_back) : null,
                            body.season_start || null,
                            body.season_end || null
                        );
                        setBanner(
                            "Solicitação em andamento no servidor (Earth Engine). Você pode recarregar ou navegar sem perder o andamento.",
                            "running"
                        );
                        pollTaskStatus(body.status_url, 0);
                        return;
                    }
                    setLoadingState(false);
                    setBanner("", "");
                    renderComparison(body);
                })
                .catch(function (err) {
                    setLoadingState(false);
                    var msg = err.message || "Falha ao carregar safras anteriores.";
                    setBanner(msg, "error");
                    setStatus("", false);
                });
        });

        applySelectDefaults(
            triggerBtn.getAttribute("data-saved-seasons"),
            triggerBtn.getAttribute("data-saved-start"),
            triggerBtn.getAttribute("data-saved-end")
        );

        var initialComparisonPayload = readJsonScript("initial-season-comparison-payload");
        if (
            initialComparisonPayload &&
            initialComparisonPayload.seasons &&
            hasUsableSeasonPoints(initialComparisonPayload.seasons)
        ) {
            renderComparison(initialComparisonPayload);
        }

        var activeStatus = triggerBtn.getAttribute("data-active-status");
        var activeTaskUrl = triggerBtn.getAttribute("data-active-task-url");
        applySelectDefaults(
            triggerBtn.getAttribute("data-active-seasons"),
            triggerBtn.getAttribute("data-active-start"),
            triggerBtn.getAttribute("data-active-end")
        );
        if (activeStatus === "FAILURE") {
            setLoadingState(false);
            setBanner(
                triggerBtn.getAttribute("data-active-error") || "Falha ao comparar safras anteriores.",
                "error"
            );
        } else if (activeTaskUrl) {
            if (activeStatus === "SUCCESS") {
                pollTaskStatus(activeTaskUrl, 0);
            } else {
                setLoadingState(true);
                setBanner(
                    "Processando séries históricas em segundo plano (Earth Engine). Você pode recarregar ou navegar sem perder o andamento.",
                    "running"
                );
                pollTaskStatus(activeTaskUrl, 0);
            }
        }
    }

    function initFarmVigorChart() {
        var canvas = document.getElementById("farm-vigor-chart");
        if (!canvas || typeof window.Chart === "undefined") return;
        var payload = readJsonScript("farm-vigor-chart-payload");
        if (!payload || !payload.labels || !payload.labels.length) return;

        var datasets = [
            {
                label: "Média da fazenda (NDVI)",
                data: payload.farm_ndvi || [],
                borderColor: "#1E6B3C",
                backgroundColor: "rgba(30, 107, 60, 0.12)",
                borderWidth: 2.5,
                tension: 0.25,
                pointRadius: 3,
                spanGaps: true,
            },
        ];

        if (payload.compare_plot_id && Array.isArray(payload.compare_ndvi)) {
            datasets.push({
                label: payload.compare_plot_name || "Talhão selecionado",
                data: payload.compare_ndvi,
                borderColor: "#D97706",
                borderDash: [5, 4],
                borderWidth: 2,
                tension: 0.25,
                pointRadius: 2.5,
                spanGaps: true,
            });
        }

        var opts = baseChartOptions("NDVI", 0, 1);
        opts.plugins.tooltip.callbacks = {
            title: function (items) {
                if (!items.length) return "";
                return "Semana de " + items[0].label;
            },
            afterBody: function (items) {
                if (!items.length) return "";
                var idx = items[0].dataIndex;
                var cov = payload.covered_pct && payload.covered_pct[idx];
                return cov !== null && cov !== undefined
                    ? "Cobertura da área na semana: " + cov.toFixed(1).replace(".", ",") + "%"
                    : "";
            },
        };

        new window.Chart(canvas.getContext("2d"), {
            type: "line",
            data: { labels: payload.labels, datasets: datasets },
            options: opts,
        });
    }

    function initIndicesHelpWidget() {
        var titleEl = document.getElementById("index-help-modal-title");
        var subtitleEl = document.getElementById("index-help-modal-subtitle");
        var bodyEl = document.getElementById("index-help-modal-body");
        var rangeEl = document.getElementById("index-help-modal-range");
        if (!titleEl || !subtitleEl || !bodyEl || !rangeEl) return;

        var definitions = {
            ndre: {
                title: "NDRE",
                subtitle: "Normalized Difference Red Edge · Clorofila",
                body: "Mede o teor de clorofila e nitrogênio no dossel fechado. Como usa a banda Red Edge, não satura tão rápido quanto o NDVI no estágio reprodutivo da soja (R1–R5) e antecipa estresse ou senescência.",
                range: "Solo aberto: 0,05 a 0,15 · Crescimento (V4–R2): 0,30 a 0,55 · Pico (R3–R5): 0,55 a 0,75",
            },
            evi: {
                title: "EVI",
                subtitle: "Enhanced Vegetation Index · Vigor corrigido",
                body: "Mede o vigor e a biomassa verde corrigindo interferências do solo e da atmosfera. Excelente para acompanhar o desenvolvimento vegetativo em talhões com palhada ou alta densidade foliar.",
                range: "Solo exposto: 0,00 a 0,10 · Vegetativo inicial: 0,10 a 0,25 · Dossel fechado (R1–R5): 0,40 a 0,65",
            },
            ndmi: {
                title: "NDMI",
                subtitle: "Normalized Difference Moisture Index · Umidade foliar",
                body: "Mede o teor de água nas folhas usando infravermelho próximo e de ondas curtas (SWIR). Ajuda a diferenciar estresse hídrico real (seca) da secagem natural pré-colheita.",
                range: "Solo seco / pré-plantio: -0,20 a 0,10 · Estresse hídrico: < 0,10 · Lavoura hidratada (R1–R5): 0,25 a 0,55",
            },
            bsi: {
                title: "BSI",
                subtitle: "Bare Soil Index · Solo exposto",
                body: "Mostra quanto chão sem vegetação está aparecendo. Funciona ao contrário do NDVI: quanto mais alto (positivo), mais terra nua visível (pré-plantio, falha ou pós-colheita); quanto mais negativo, mais coberto pela lavoura.",
                range: "Terra aparecendo (pré-plantio / pós-colheita / falha): +0,05 a +0,35 · Solo coberto pela lavoura: -0,40 a -0,10",
            },
            sar_vh: {
                title: "SAR VH",
                subtitle: "Sentinel-1 Radar · Volume de biomassa (dB)",
                body: "Medição de radar (banda C) que atravessa nuvens e chuva. A polarização VH é muito sensível ao volume de folhas e ramos: quando a colheitadeira corta a soja, o valor cai bruscamente mesmo em semanas nubladas.",
                range: "Solo seco / pós-colheita: -24 a -18 dB · Emergência: -22 a -17 dB · Pico de biomassa: -13 a -11 dB",
            },
            sar_vv: {
                title: "SAR VV",
                subtitle: "Sentinel-1 Radar · Estrutura e umidade (dB)",
                body: "Polarização vertical do radar Sentinel-1 (banda C), sensível à estrutura física das plantas, rugosidade do solo e umidade superficial, complementando o VH em períodos chuvosos.",
                range: "Solo seco: -18 a -14 dB · Solo úmido / preparo: -12 a -8 dB · Pico de biomassa: -10 a -7 dB",
            },
            eudr: {
                title: "Uso do solo & EUDR (MapBiomas)",
                subtitle: "Regra Europeia Antidesmatamento · Corte 31/12/2020",
                body: "Compara a vegetação nativa registrada no MapBiomas em 2020 com o ano mais recente do talhão. Se houver redução de vegetação nativa após 2020, exibe Alerta pós-2020 — que pode indicar abertura irregular ou apenas variação de borda perto de mata ciliar (resolução de 30 m), servindo como sinal para auditoria.",
                range: "Lavoura consolidada: 0% de perda nativa pós-2020 · Alerta pós-2020: redução detectada após 2020",
            },
            farm_attention: {
                title: "Talhões que pedem atenção",
                subtitle: "Priorização automática entre os talhões da fazenda",
                body: "Destaca somente talhões com risco factual: bloqueio ou alerta socioambiental/EUDR, umidade foliar (NDMI) bem abaixo dos demais talhões já fechados, manchas internas com lavoura ativa (NDVI ≥ 0,35) ou mais de 30 dias sem imagem óptica limpa por nuvens.",
                range: "Crítico: embargo ou EUDR · Atenção: estresse hídrico / lavoura manchada · Info: > 30 dias sem leitura",
            },
            farm_coverage: {
                title: "Cobertura atual (ha)",
                subtitle: "Foto do estágio vegetativo via Sentinel-2 (10 m)",
                body: "Agrupa a área de cada talhão pela faixa de NDVI da última leitura óptica válida. Não tenta adivinhar se a planta está crescendo ou secando — mostra objetivamente quanto da fazenda está coberto vs. solo exposto hoje.",
                range: "Dossel fechado: NDVI ≥ 0,70 · Vegetativo: 0,45–0,69 · Emergência: 0,25–0,44 · Solo exposto: < 0,25",
            },
            farm_compliance: {
                title: "Compliance da propriedade",
                subtitle: "Soma em hectares dos cruzamentos PostGIS",
                body: "Consolida a área dos talhões conforme a checagem socioambiental mais recente contra embargos do IBAMA, alertas PRODES, Terras Indígenas (FUNAI) e Unidades de Conservação (ICMBio).",
                range: "Conforme: 0 sobreposição · Atenção: alerta PRODES · Bloqueado: embargo IBAMA, FUNAI ou ICMBio",
            },
            farm_land_use: {
                title: "Histórico do uso do solo (MapBiomas)",
                subtitle: "Vocação consolidada da fazenda (ano fechado)",
                body: "Mostra a composição média ponderada pela área do último ano consolidado do MapBiomas Coleção 9, separando Soja (código 39) de outras lavouras, pastagem e vegetação nativa. Por ser dado anual do último ano publicado, representa o histórico da área e não o plantio em tempo real desta semana.",
                range: "Ideal para originação/crédito: confirmar histórico agrícola consolidado e ausência de conversão pós-2020",
            },
            farm_vigor_chart: {
                title: "Vigor semanal médio da fazenda (NDVI)",
                subtitle: "Curva ponderada pela área em hectares",
                body: "Calcula o NDVI médio semanal da fazenda ponderado pela área de cada talhão. Para evitar que apenas 1 ou 2 talhões sem nuvem distorçam a curva inteira, os pontos da fazenda só aparecem nas semanas em que pelo menos 50% da área monitorada teve leitura limpa. Use \"Comparar talhão\" para enxergar um talhão específico sobre a média da propriedade.",
                range: "Linha verde: média da fazenda (≥ 50% da área) · Linha laranja tracejada: talhão comparado",
            },
        };

        document.querySelectorAll("[data-index-help]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var key = btn.getAttribute("data-index-help");
                var info = definitions[key];
                if (!info) return;
                titleEl.textContent = info.title;
                subtitleEl.textContent = info.subtitle;
                bodyEl.textContent = info.body;
                rangeEl.textContent = info.range;
            });
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        initPlotSatelliteCharts();
        initSeasonComparison();
        initFarmVigorChart();
        initIndicesHelpWidget();
    });
})();
