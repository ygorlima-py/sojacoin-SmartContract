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

    function baseChartOptions(yLabel, suggestedMin, suggestedMax) {
        return {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: "index", intersect: false },
            plugins: {
                legend: {
                    position: "top",
                    align: "end",
                    labels: {
                        boxWidth: 10,
                        boxHeight: 10,
                        usePointStyle: true,
                        pointStyle: "circle",
                        color: "#334155",
                        font: { size: 11, weight: "500" },
                    },
                },
                tooltip: {
                    backgroundColor: "#0F172A",
                    titleColor: "#F8FAFC",
                    bodyColor: "#E2E8F0",
                    padding: 10,
                    cornerRadius: 6,
                },
            },
            scales: {
                x: {
                    grid: { display: false },
                    ticks: { color: "#78837A", font: { size: 11 }, maxRotation: 0 },
                },
                y: {
                    suggestedMin: suggestedMin,
                    suggestedMax: suggestedMax,
                    title: {
                        display: Boolean(yLabel),
                        text: yLabel || "",
                        color: "#78837A",
                        font: { size: 11 },
                    },
                    grid: { color: "#F1F3EF" },
                    ticks: { color: "#78837A", font: { size: 11 } },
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
        var chartInstance = null;

        function buildOpticalConfig(mode) {
            var labels = optical.labels || [];
            if (!labels.length) return null;

            var options = baseChartOptions("Índice espectral", 0, 1);
            options.plugins.tooltip.callbacks = {
                afterBody: function (items) {
                    if (!items.length) return "";
                    var idx = items[0].dataIndex;
                    var pct = optical.valid_pixel_pct && optical.valid_pixel_pct[idx];
                    return pct !== null && pct !== undefined
                        ? "Pixels limpos: " + Math.round(pct) + "%"
                        : "";
                },
            };

            if (mode === "moisture") {
                return {
                    type: "line",
                    data: {
                        labels: labels,
                        datasets: [
                            {
                                label: "NDMI (Umidade)",
                                data: optical.ndmi || [],
                                borderColor: "#0284C7",
                                backgroundColor: "rgba(2, 132, 199, 0.08)",
                                borderWidth: 2,
                                tension: 0.25,
                                pointRadius: 2.5,
                                fill: true,
                                spanGaps: true,
                            },
                            {
                                label: "BSI (Solo exposto)",
                                data: optical.bsi || [],
                                borderColor: "#D97706",
                                borderDash: [5, 4],
                                borderWidth: 2,
                                tension: 0.25,
                                pointRadius: 2.5,
                                fill: false,
                                spanGaps: true,
                            },
                        ],
                    },
                    options: baseChartOptions("Índice (-1 a 1)", -0.5, 0.8),
                };
            }

            return {
                type: "line",
                data: {
                    labels: labels,
                    datasets: [
                        {
                            label: "NDVI",
                            data: optical.ndvi || [],
                            borderColor: "#15803D",
                            backgroundColor: "rgba(21, 128, 61, 0.08)",
                            borderWidth: 2.2,
                            tension: 0.25,
                            pointRadius: 2.5,
                            fill: true,
                            spanGaps: true,
                        },
                        {
                            label: "NDRE",
                            data: optical.ndre || [],
                            borderColor: "#0F766E",
                            borderDash: [5, 4],
                            borderWidth: 1.8,
                            tension: 0.25,
                            pointRadius: 2,
                            fill: false,
                            spanGaps: true,
                        },
                        {
                            label: "EVI",
                            data: optical.evi || [],
                            borderColor: "#2563EB",
                            borderDash: [2, 3],
                            borderWidth: 1.8,
                            tension: 0.25,
                            pointRadius: 2,
                            fill: false,
                            spanGaps: true,
                        },
                    ],
                },
                options: options,
            };
        }

        function buildSarConfig() {
            var asc = sar.ascending || [];
            var desc = sar.descending || [];
            if (!asc.length && !desc.length) return null;

            var dateMap = {};
            asc.forEach(function (pt) {
                dateMap[pt.date] = dateMap[pt.date] || { label: pt.label };
                dateMap[pt.date].asc = pt.vh_db;
            });
            desc.forEach(function (pt) {
                dateMap[pt.date] = dateMap[pt.date] || { label: pt.label };
                dateMap[pt.date].desc = pt.vh_db;
            });

            var sortedDates = Object.keys(dateMap).sort();
            var labels = sortedDates.map(function (d) { return dateMap[d].label; });
            var ascSeries = sortedDates.map(function (d) {
                return dateMap[d].asc !== undefined ? dateMap[d].asc : null;
            });
            var descSeries = sortedDates.map(function (d) {
                return dateMap[d].desc !== undefined ? dateMap[d].desc : null;
            });

            return {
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
                            pointRadius: 3,
                            spanGaps: true,
                        },
                        {
                            label: "VH Descendente (dB)",
                            data: descSeries,
                            borderColor: "#7C3AED",
                            borderDash: [5, 4],
                            borderWidth: 2,
                            tension: 0.2,
                            pointRadius: 3,
                            spanGaps: true,
                        },
                    ],
                },
                options: baseChartOptions("Retroespalhamento (dB)", -25, -5),
            };
        }

        function renderMode(mode) {
            var config = mode === "sar" ? buildSarConfig() : buildOpticalConfig(mode);
            if (chartInstance) {
                chartInstance.destroy();
                chartInstance = null;
            }
            if (!config) {
                canvas.classList.add("hidden");
                if (emptyState) emptyState.classList.remove("hidden");
                return;
            }
            canvas.classList.remove("hidden");
            if (emptyState) emptyState.classList.add("hidden");
            chartInstance = new window.Chart(canvas.getContext("2d"), config);
        }

        var tabButtons = document.querySelectorAll("[data-sat-tab]");
        tabButtons.forEach(function (btn) {
            btn.addEventListener("click", function () {
                var targetMode = btn.getAttribute("data-sat-tab");
                tabButtons.forEach(function (other) {
                    var active = other === btn;
                    other.setAttribute("aria-selected", active ? "true" : "false");
                    other.classList.toggle("bg-white", active);
                    other.classList.toggle("text-[#17211A]", active);
                    other.classList.toggle("font-semibold", active);
                    other.classList.toggle("shadow-sm", active);
                    other.classList.toggle("text-[#647166]", !active);
                    other.classList.toggle("font-medium", !active);
                });
                renderMode(targetMode);
            });
        });

        renderMode("vigor");
    }

    function initSeasonComparison() {
        var triggerBtn = document.getElementById("compare-seasons-btn");
        if (!triggerBtn) return;

        var url = triggerBtn.getAttribute("data-url");
        var seasonsSelect = document.getElementById("compare-seasons-count");
        var startInput = document.getElementById("compare-season-start");
        var endInput = document.getElementById("compare-season-end");
        var statusBox = document.getElementById("season-comparison-status");
        var resultsBox = document.getElementById("season-comparison-results");
        var tbody = document.getElementById("season-comparison-tbody");
        var canvas = document.getElementById("season-comparison-chart");
        var chart = null;

        var palette = [
            { color: "#15803D", dash: [], width: 2.6 },
            { color: "#2563EB", dash: [6, 4], width: 1.8 },
            { color: "#D97706", dash: [4, 3], width: 1.8 },
            { color: "#64748B", dash: [2, 3], width: 1.6 },
            { color: "#7C3AED", dash: [8, 3, 2, 3], width: 1.6 },
        ];

        function toMonthDay(raw, fallback) {
            var val = (raw || "").trim();
            if (/^\d{4}-\d{2}-\d{2}$/.test(val)) return val.slice(5, 10);
            if (/^\d{2}-\d{2}$/.test(val)) return val;
            return fallback;
        }

        triggerBtn.addEventListener("click", function () {
            if (!url) return;
            var params = new URLSearchParams({
                seasons_back: seasonsSelect ? seasonsSelect.value : "5",
                season_start: toMonthDay(startInput ? startInput.value : "", "09-01"),
                season_end: toMonthDay(endInput ? endInput.value : "", "04-30"),
            });

            triggerBtn.disabled = true;
            if (statusBox) {
                statusBox.textContent = "Consultando séries históricas...";
                statusBox.className = "mt-3 text-[12px] text-slate-600";
            }

            fetch(url + "?" + params.toString(), {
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
                        throw new Error(res.body && res.body.error ? res.body.error : "Erro ao comparar safras.");
                    }
                    var seasons = (res.body && res.body.seasons) || [];
                    if (!seasons.length) {
                        if (statusBox) {
                            statusBox.textContent = "Nenhuma observação disponível para a janela selecionada.";
                        }
                        if (resultsBox) resultsBox.classList.add("hidden");
                        return;
                    }

                    if (statusBox) statusBox.textContent = "";
                    if (resultsBox) resultsBox.classList.remove("hidden");

                    if (tbody) {
                        tbody.innerHTML = "";
                        seasons.forEach(function (season, idx) {
                            var tr = document.createElement("tr");
                            tr.className = "border-b border-slate-100 last:border-0";
                            var style = palette[idx % palette.length];
                            tr.innerHTML =
                                '<td class="py-2 pr-3 font-medium text-slate-900"><span class="mr-2 inline-block h-2 w-2 rounded-full" style="background:' +
                                style.color +
                                '"></span>' +
                                season.label +
                                "</td>" +
                                '<td class="py-2 px-3 tabular-nums text-slate-700">' +
                                (season.peak_ndvi !== null ? season.peak_ndvi.toFixed(2) : "—") +
                                "</td>" +
                                '<td class="py-2 px-3 tabular-nums text-slate-700">' +
                                (season.mean_ndvi !== null ? season.mean_ndvi.toFixed(2) : "—") +
                                "</td>" +
                                '<td class="py-2 pl-3 text-right tabular-nums text-slate-600">' +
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
                                data: (season.points || []).map(function (pt) {
                                    return { x: pt.day_of_season, y: pt.ndvi };
                                }),
                                borderColor: style.color,
                                borderDash: style.dash,
                                borderWidth: style.width,
                                tension: 0.25,
                                pointRadius: 2,
                                spanGaps: true,
                            };
                        });

                        if (chart) chart.destroy();
                        var opts = baseChartOptions("NDVI médio", 0, 1);
                        opts.scales.x = {
                            type: "linear",
                            title: {
                                display: true,
                                text: "Dias desde o início da janela",
                                color: "#64748B",
                                font: { size: 11 },
                            },
                            grid: { color: "#F1F5F9" },
                            ticks: { color: "#64748B", font: { size: 11 } },
                        };
                        chart = new window.Chart(canvas.getContext("2d"), {
                            type: "line",
                            data: { datasets: datasets },
                            options: opts,
                        });
                    }
                })
                .catch(function (err) {
                    if (statusBox) {
                        statusBox.textContent = err.message || "Falha ao carregar safras anteriores.";
                        statusBox.className = "mt-3 text-[12px] text-rose-600";
                    }
                })
                .finally(function () {
                    triggerBtn.disabled = false;
                });
        });
    }

    function initFarmClimateChart() {
        var canvas = document.getElementById("farm-climate-chart");
        if (!canvas || typeof window.Chart === "undefined") return;
        var payload = readJsonScript("farm-climate-chart-payload");
        if (!payload || !payload.labels || !payload.labels.length) return;

        var opts = baseChartOptions("Chuva (mm)", 0, undefined);
        opts.scales.yTemp = {
            position: "right",
            grid: { display: false },
            title: { display: true, text: "Temp. máx (°C)", color: "#64748B", font: { size: 11 } },
            ticks: { color: "#64748B", font: { size: 11 } },
        };

        new window.Chart(canvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: payload.labels,
                datasets: [
                    {
                        label: "Chuva (mm)",
                        data: payload.rain_mm || [],
                        backgroundColor: "rgba(37, 99, 235, 0.78)",
                        borderRadius: 4,
                        maxBarThickness: 26,
                        yAxisID: "y",
                    },
                    {
                        type: "line",
                        label: "Temp. máx (°C)",
                        data: payload.temp_max_c || [],
                        borderColor: "#D97706",
                        borderWidth: 2,
                        tension: 0.25,
                        pointRadius: 2.5,
                        yAxisID: "yTemp",
                        spanGaps: true,
                    },
                ],
            },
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
                body: "Identifica solo descoberto antes da emergência ou logo após a colheita. Ajuda a confirmar preparo de plantio, dessecação ou corte completo da lavoura.",
                range: "Dossel denso (pico): -0,40 a -0,10 · Solo exposto / preparo / pós-colheita: +0,05 a +0,35",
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
        initFarmClimateChart();
        initIndicesHelpWidget();
    });
})();
