/**
 * XSS-safe Markdown-to-DOM renderer for SojaCoin AI Copilot.
 *
 * Security invariants:
 * - Builds nodes strictly with ``document.createElement`` and ``textContent``.
 * - Links allow only ``http:`` and ``https:`` URLs.
 */
(function (global) {
    "use strict";

    const ns = (global.SojaCopilot = global.SojaCopilot || {});

    function appendInlineNodes(parent, text) {
        const source = String(text || "");
        const pattern =
            /(`[^`\n]+`|\*\*[^*\n]+?\*\*|__[^_\n]+?__|\*[^*\n]+?\*|\[[^\]\n]+\]\([^)\s]+\))/g;
        let lastIndex = 0;
        let match;

        while ((match = pattern.exec(source)) !== null) {
            if (match.index > lastIndex) {
                parent.appendChild(
                    document.createTextNode(source.slice(lastIndex, match.index))
                );
            }

            const token = match[0];
            if (token.startsWith("`") && token.endsWith("`")) {
                const code = document.createElement("code");
                code.textContent = token.slice(1, -1);
                parent.appendChild(code);
            } else if (
                (token.startsWith("**") && token.endsWith("**")) ||
                (token.startsWith("__") && token.endsWith("__"))
            ) {
                const strong = document.createElement("strong");
                strong.textContent = token.slice(2, -2);
                parent.appendChild(strong);
            } else if (token.startsWith("*") && token.endsWith("*")) {
                const em = document.createElement("em");
                em.textContent = token.slice(1, -1);
                parent.appendChild(em);
            } else if (token.startsWith("[")) {
                const linkMatch = /^\[([^\]\n]+)\]\(([^)\s]+)\)$/.exec(token);
                if (linkMatch && ns.isSafeHttpUrl(linkMatch[2])) {
                    const anchor = document.createElement("a");
                    anchor.href = linkMatch[2];
                    anchor.target = "_blank";
                    anchor.rel = "noopener noreferrer";
                    anchor.textContent = linkMatch[1];
                    parent.appendChild(anchor);
                } else {
                    parent.appendChild(document.createTextNode(token));
                }
            } else {
                parent.appendChild(document.createTextNode(token));
            }
            lastIndex = pattern.lastIndex;
        }

        if (lastIndex < source.length) {
            parent.appendChild(document.createTextNode(source.slice(lastIndex)));
        }
    }

    function splitTableRow(line) {
        let trimmed = line.trim();
        if (trimmed.startsWith("|")) {
            trimmed = trimmed.slice(1);
        }
        if (trimmed.endsWith("|")) {
            trimmed = trimmed.slice(0, -1);
        }
        return trimmed.split("|").map(function (cell) {
            return cell.trim();
        });
    }

    function isTableSeparatorLine(line) {
        const trimmed = line.trim();
        if (!trimmed.includes("-")) {
            return false;
        }
        const cells = splitTableRow(trimmed);
        return (
            cells.length > 0 &&
            cells.every(function (cell) {
                return /^:?-{3,}:?$/.test(cell);
            })
        );
    }

    function buildCodeBlock(lang, codeText) {
        const wrapper = document.createElement("div");
        wrapper.className = "copilot-code-block";

        const header = document.createElement("div");
        header.className = "copilot-code-header";

        const label = document.createElement("span");
        label.textContent = lang ? lang : gettext("texto");
        header.appendChild(label);

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className =
            "cursor-pointer rounded px-1.5 py-0.5 text-[11px] font-medium text-[#465349] transition hover:bg-white hover:text-[#17211A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
        copyBtn.textContent = gettext("Copiar");
        copyBtn.addEventListener("click", function () {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard
                    .writeText(codeText)
                    .then(function () {
                        copyBtn.textContent = gettext("Copiado");
                        window.setTimeout(function () {
                            copyBtn.textContent = gettext("Copiar");
                        }, 1500);
                    })
                    .catch(function () {});
            }
        });
        header.appendChild(copyBtn);

        const pre = document.createElement("pre");
        const code = document.createElement("code");
        code.textContent = codeText;
        pre.appendChild(code);

        wrapper.appendChild(header);
        wrapper.appendChild(pre);
        return wrapper;
    }

    function renderSafeMarkdown(container, markdownText) {
        const fragment = document.createDocumentFragment();
        const normalized = String(markdownText || "").replace(/\r\n?/g, "\n");
        const lines = normalized.split("\n");
        let idx = 0;

        while (idx < lines.length) {
            const rawLine = lines[idx];
            const trimmed = rawLine.trim();

            if (!trimmed) {
                idx += 1;
                continue;
            }

            const fenceMatch = /^```([a-zA-Z0-9_+-]*)\s*$/.exec(trimmed);
            if (fenceMatch) {
                const lang = fenceMatch[1] || "";
                const codeLines = [];
                idx += 1;
                while (idx < lines.length && !/^```\s*$/.test(lines[idx].trim())) {
                    codeLines.push(lines[idx]);
                    idx += 1;
                }
                if (idx < lines.length) {
                    idx += 1;
                }
                fragment.appendChild(buildCodeBlock(lang, codeLines.join("\n")));
                continue;
            }

            if (/^([-*_]){3,}$/.test(trimmed)) {
                fragment.appendChild(document.createElement("hr"));
                idx += 1;
                continue;
            }

            const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
            if (headingMatch) {
                const heading = document.createElement("h" + headingMatch[1].length);
                appendInlineNodes(heading, headingMatch[2]);
                fragment.appendChild(heading);
                idx += 1;
                continue;
            }

            if (
                rawLine.includes("|") &&
                idx + 1 < lines.length &&
                isTableSeparatorLine(lines[idx + 1])
            ) {
                const headerCells = splitTableRow(rawLine);
                idx += 2;
                const bodyRows = [];
                while (idx < lines.length) {
                    const rowLine = lines[idx].trim();
                    if (!rowLine || !rowLine.includes("|")) {
                        break;
                    }
                    bodyRows.push(splitTableRow(rowLine));
                    idx += 1;
                }

                const tableWrap = document.createElement("div");
                tableWrap.className = "copilot-table-wrap";
                const table = document.createElement("table");
                const thead = document.createElement("thead");
                const headTr = document.createElement("tr");
                headerCells.forEach(function (cellText) {
                    const th = document.createElement("th");
                    appendInlineNodes(th, cellText);
                    headTr.appendChild(th);
                });
                thead.appendChild(headTr);
                table.appendChild(thead);

                if (bodyRows.length > 0) {
                    const tbody = document.createElement("tbody");
                    bodyRows.forEach(function (rowCells) {
                        const tr = document.createElement("tr");
                        for (let col = 0; col < headerCells.length; col += 1) {
                            const td = document.createElement("td");
                            appendInlineNodes(td, rowCells[col] || "");
                            tr.appendChild(td);
                        }
                        tbody.appendChild(tr);
                    });
                    table.appendChild(tbody);
                }

                tableWrap.appendChild(table);
                fragment.appendChild(tableWrap);
                continue;
            }

            if (trimmed.startsWith(">")) {
                const quoteLines = [];
                while (idx < lines.length && lines[idx].trim().startsWith(">")) {
                    quoteLines.push(lines[idx].trim().replace(/^>\s?/, ""));
                    idx += 1;
                }
                const quote = document.createElement("blockquote");
                quoteLines.forEach(function (qLine, qIdx) {
                    if (qIdx > 0) {
                        quote.appendChild(document.createElement("br"));
                    }
                    appendInlineNodes(quote, qLine);
                });
                fragment.appendChild(quote);
                continue;
            }

            if (/^[-*+]\s+/.test(trimmed)) {
                const ul = document.createElement("ul");
                while (idx < lines.length && /^[-*+]\s+/.test(lines[idx].trim())) {
                    const li = document.createElement("li");
                    appendInlineNodes(li, lines[idx].trim().replace(/^[-*+]\s+/, ""));
                    ul.appendChild(li);
                    idx += 1;
                }
                fragment.appendChild(ul);
                continue;
            }

            if (/^\d+\.\s+/.test(trimmed)) {
                const ol = document.createElement("ol");
                while (idx < lines.length && /^\d+\.\s+/.test(lines[idx].trim())) {
                    const li = document.createElement("li");
                    appendInlineNodes(li, lines[idx].trim().replace(/^\d+\.\s+/, ""));
                    ol.appendChild(li);
                    idx += 1;
                }
                fragment.appendChild(ol);
                continue;
            }

            const paraLines = [];
            while (idx < lines.length) {
                const candidate = lines[idx];
                const candidateTrimmed = candidate.trim();
                if (
                    !candidateTrimmed ||
                    /^```/.test(candidateTrimmed) ||
                    /^#{1,4}\s+/.test(candidateTrimmed) ||
                    /^[-*+]\s+/.test(candidateTrimmed) ||
                    /^\d+\.\s+/.test(candidateTrimmed) ||
                    candidateTrimmed.startsWith(">") ||
                    /^([-*_]){3,}$/.test(candidateTrimmed) ||
                    (candidate.includes("|") &&
                        idx + 1 < lines.length &&
                        isTableSeparatorLine(lines[idx + 1]))
                ) {
                    break;
                }
                paraLines.push(candidate);
                idx += 1;
            }
            const p = document.createElement("p");
            paraLines.forEach(function (pLine, pIdx) {
                if (pIdx > 0) {
                    p.appendChild(document.createElement("br"));
                }
                appendInlineNodes(p, pLine);
            });
            fragment.appendChild(p);
        }

        container.replaceChildren(fragment);
    }

    ns.renderSafeMarkdown = renderSafeMarkdown;
})(window);
