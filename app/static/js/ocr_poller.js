/**
 * Shared asynchronous/synchronous OCR upload & polling helper (`window.SojacoinOCR`).
 *
 * Designed so any Django app (barter, receipts, redemptions) can submit a document
 * to its own permission-scoped OCR endpoint and seamlessly handle either:
 *   - HTTP 200: immediate extracted field JSON (e.g., XML or synchronous OCR)
 *   - HTTP 202: queued Celery job (`{status: "pending", task_id, status_url}`),
 *     polled automatically via GET `status_url` until `completed` or `failed`.
 */
(function (global) {
    "use strict";

    function waitWithAbort(ms, signal) {
        return new Promise(function (resolve, reject) {
            if (signal && signal.aborted) {
                reject(new DOMException("Aborted", "AbortError"));
                return;
            }
            const timerId = global.setTimeout(function () {
                if (signal) signal.removeEventListener("abort", onAbort);
                resolve();
            }, ms);

            function onAbort() {
                global.clearTimeout(timerId);
                reject(new DOMException("Aborted", "AbortError"));
            }

            if (signal) {
                signal.addEventListener("abort", onAbort, { once: true });
            }
        });
    }

    /**
     * Submit an OCR upload and resolve with the extracted field payload.
     *
     * @param {Object} options
     * @param {string} options.url - App-scoped OCR upload endpoint URL.
     * @param {FormData} options.formData - Multipart form payload containing the file.
     * @param {string} options.csrfToken - Django CSRF token.
     * @param {AbortSignal} [options.signal] - Optional abort signal cancelling request & polling.
     * @param {Function} [options.onQueued] - Optional callback invoked when backend returns HTTP 202.
     * @param {number} [options.pollIntervalMs=1200] - Delay between status polls in milliseconds.
     * @param {number} [options.maxAttempts=90] - Max polling attempts before timing out.
     * @returns {Promise<Object>} Extracted field object.
     */
    async function submitAndPoll(options) {
        const pollIntervalMs = options.pollIntervalMs || 1200;
        const maxAttempts = options.maxAttempts || 90;

        const resp = await fetch(options.url, {
            method: "POST",
            headers: {
                Accept: "application/json",
                "X-CSRFToken": options.csrfToken,
            },
            body: options.formData,
            signal: options.signal,
        });

        let payload = {};
        try {
            payload = await resp.json();
        } catch (_parseErr) {
            payload = {};
        }

        if (resp.status === 200) {
            return payload;
        }

        if (resp.status !== 202 || !payload || !payload.status_url) {
            const err = new Error((payload && payload.error) || "OCR request failed");
            err.status = resp.status;
            throw err;
        }

        if (typeof options.onQueued === "function") {
            options.onQueued(payload);
        }

        for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
            await waitWithAbort(pollIntervalMs, options.signal);

            const statusResp = await fetch(payload.status_url, {
                method: "GET",
                headers: { Accept: "application/json" },
                signal: options.signal,
            });

            let statusPayload = {};
            try {
                statusPayload = await statusResp.json();
            } catch (_parseErr) {
                statusPayload = {};
            }

            if (statusResp.ok && statusPayload.status === "completed") {
                return statusPayload.data || {};
            }

            if (!statusResp.ok || statusPayload.status === "failed") {
                const err = new Error((statusPayload && statusPayload.error) || "OCR task failed");
                err.status = statusResp.status;
                throw err;
            }
        }

        throw new Error("A leitura do documento demorou mais que o esperado.");
    }

    global.SojacoinOCR = {
        submitAndPoll: submitAndPoll,
    };
})(window);
