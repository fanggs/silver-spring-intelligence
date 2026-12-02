"use strict";

// Local testing uses the API on this computer. The hosted page uses Render.
const isLocal = ["localhost", "127.0.0.1"].includes(window.location.hostname);
const API_BASE_URL = isLocal ? "http://127.0.0.1:8000" : "https://civiclens-api-ack0.onrender.com";
const SCOPE_MESSAGE = "I can't answer that from the data I have. I can tell you about population, languages spoken at home, household income, foreign-born residents, housing, commuting, local businesses, venues and transit stops for Silver Spring, Maryland and its neighborhoods, how those have changed since 2016, and how Silver Spring compares with the rest of Montgomery County. I can also show reported crime, building permits and pedestrian-struck dispatches year by year.";

function initAppPage() {
    const element = (id) => document.getElementById(id);

    const ui = {
        banner: element("modeBanner"),
        form: element("askForm"),
        question: element("questionInput"),
        askButton: element("askButton"),
        state: element("answerState"),
        result: element("answerResult"),
        answer: element("answerText"),
        notes: element("answerNotes"),
        visual: element("answerVisual"),
        visualTitle: element("answerVisualTitle"),
        visualItems: element("answerVisualItems"),
        trendChart: element("answerTrendChart"),
        trendReadout: element("answerTrendReadout"),
        visualNote: element("answerVisualNote"),
        action: element("answerAction"),
        nextStep: element("answerNextStep"),
        details: element("answerDetails"),
        heads: element("supportHeads"),
        sources: element("sourceList"),
        rows: element("supportRows"),
        layerStatus: element("layerStatus"),
        mapFallback: element("mapFallback")
    };

    let map = null;
    let tractLayer = null;
    let businessLayer = null;
    // The pin for a place the user clicked in an answer. One at a time.
    let focusMarker = null;
    // Rings around the places an answer is about.
    let answerRingLayer = null;
    const ANSWER_RING_COLOR = "#ffd21f";
    const tractLayersByGeoid = new Map();
    let activeGeoids = new Set();
    let boundaryLayer = null;
    const hiddenBusinessGroups = new Set();
    let businessDataLoaded = false;
    let businessPoints = [];
    const placeNamesByGeoid = new Map();
    const tractPropsByGeoid = new Map();
    const tractGeometryByGeoid = new Map();
    let highlightScope = "selection";
    let demoMode = false;

    // These objects use Alan's final API field names. All demo content is synthetic.
    const demoAnswer = {
        answer: "DEMO ONLY: This is a preview of where a real, source-backed answer from Alan's server will appear.",
        highlight_geoids: ["DEMO-001", "DEMO-002"],
        table: [{ label: "Sample value — not a real statistic", value: 0 }],
        sources: [{
            label: "Example link: Census API documentation (not evidence for demo data)",
            url: "https://www.census.gov/data/developers.html"
        }]
    };

    const demoTracts = {
        type: "FeatureCollection",
        features: [
            {
                type: "Feature",
                properties: { geoid: "DEMO-001", name: "Synthetic demo tract 1" },
                geometry: {
                    type: "Polygon",
                    coordinates: [[
                        [-77.046, 38.977], [-77.026, 38.977], [-77.026, 38.995],
                        [-77.046, 38.995], [-77.046, 38.977]
                    ]]
                }
            },
            {
                type: "Feature",
                properties: { geoid: "DEMO-002", name: "Synthetic demo tract 2" },
                geometry: {
                    type: "Polygon",
                    coordinates: [[
                        [-77.026, 38.977], [-77.007, 38.977], [-77.007, 38.995],
                        [-77.026, 38.995], [-77.026, 38.977]
                    ]]
                }
            },
            {
                type: "Feature",
                properties: { geoid: "DEMO-003", name: "Synthetic demo tract 3" },
                geometry: {
                    type: "Polygon",
                    coordinates: [[
                        [-77.046, 38.995], [-77.026, 38.995], [-77.026, 39.012],
                        [-77.046, 39.012], [-77.046, 38.995]
                    ]]
                }
            },
            {
                type: "Feature",
                properties: { geoid: "DEMO-004", name: "Synthetic demo tract 4" },
                geometry: {
                    type: "Polygon",
                    coordinates: [[
                        [-77.026, 38.995], [-77.007, 38.995], [-77.007, 39.012],
                        [-77.026, 39.012], [-77.026, 38.995]
                    ]]
                }
            }
        ]
    };

    const demoBusinesses = [
        {
            name: "Synthetic demo business A",
            category: "example",
            latitude: 38.99487,
            longitude: -77.02489,
            geoid: "DEMO-002"
        },
        {
            name: "Synthetic demo business B",
            category: "example",
            latitude: 38.988,
            longitude: -77.031,
            geoid: "DEMO-001"
        }
    ];

    function setBanner(message, kind = "") {
        // Nothing to say when it works. A bar naming ACS vintages is for us,
        // not for someone trying to find out about their neighbourhood, so
        // the banner only appears when something is actually wrong.
        // "demo" stays visible on purpose: it warns that the figures on
        // screen are synthetic, which the user must not miss.
        const isProblem = kind === "warning" || kind === "error" || kind === "demo";
        ui.banner.hidden = !isProblem;
        ui.banner.textContent = isProblem ? message : "";
        ui.banner.className = `app-banner${isProblem ? ` is-${kind}` : ""}`;
    }

    function showMessage(message, isError = false) {
        ui.result.hidden = true;
        ui.state.hidden = false;
        ui.state.textContent = message;
        ui.state.classList.toggle("is-error", isError);
    }

    function validUrl(value) {
        if (typeof value !== "string" || !/^https?:\/\//i.test(value.trim())) return null;
        try {
            return new URL(value).href;
        } catch (_error) {
            return null;
        }
    }

    function renderAnswer(payload) {
        element("answerSavedNote").hidden = true;
        // A follow-up is answered as a stand-alone question; say which, so a
        // wrong carry-over ("Fenton Village" kept by mistake) is visible.
        const asked = typeof payload?.asked === "string" ? payload.asked.trim() : "";
        element("answerAsked").textContent = asked ? `Answered as: “${asked}”` : "";
        element("answerAsked").hidden = !asked;
        const summary = typeof payload?.summary === "string" ? payload.summary.trim() : "";
        const answer = summary || (typeof payload?.answer === "string" ? payload.answer.trim() : "");
        const allNotes = Array.isArray(payload?.notes) ? payload.notes.filter(note => typeof note === "string") : [];
        // Notes that must stay visible under the answer. The "only the first N
        // results" notice comes first from the API and always shows.
        const essential = allNotes.filter(note => /the first [\d,]+ (?:of [\d,]+ )?results|incomplete|Race and Hispanic|approximate|not measure self|do not measure foot/i.test(note));
        const notes = summary ? essential.slice(0, 2).join(" ") : "";
        element("methodologyNotes").textContent = allNotes.join(" ");
        const highlights = Array.isArray(payload?.highlight_geoids) ? payload.highlight_geoids : [];
        const sources = Array.isArray(payload?.sources) ? payload.sources : [];

        activeGeoids = new Set(highlights.map(String));
        ensureTracts([...activeGeoids]);
        // "area" means the answer is about Silver Spring as a whole, not a
        // selection inside it, so the map shades it softly instead of
        // lighting 19 tracts up as if they were a result.
        highlightScope = ["area", "boundary", "none"].includes(payload?.highlight_scope) ? payload.highlight_scope : "selection";
        // An answer with places frames those places (renderAnswerPlaces);
        // a second, animated zoom to the areas here would override it.
        updateHighlights({ keepView: answer && answerPlaces(payload).places.length > 0 });
        refreshLegendForSelection();

        if (!answer) {
            showMessage(SCOPE_MESSAGE, true);
            return;
        }

        ui.state.hidden = true;
        ui.result.hidden = false;
        ui.answer.textContent = answer;
        ui.notes.textContent = notes;
        ui.notes.hidden = !notes;
        ui.nextStep.textContent = typeof payload?.next_step === "string" ? payload.next_step.trim() : "";
        ui.action.hidden = !ui.nextStep.textContent;
        ui.details.open = false;
        if (focusMarker && map) { map.removeLayer(focusMarker); focusMarker = null; }
        renderVisual(payload?.visual);
        renderSupportingData(payload);
        renderEvidence(payload);
        renderAnswerPlaces(payload);
        renderStatistic(payload);
        ui.sources.replaceChildren();

        sources.forEach((source) => {
            const href = validUrl(source?.url);
            if (!href) return;

            const item = document.createElement("li");
            const link = document.createElement("a");
            link.href = href;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = String(source.label || href);
            item.appendChild(link);
            ui.sources.appendChild(item);
        });

        if (!ui.sources.children.length) {
            const item = document.createElement("li");
            item.textContent = "No clickable sources were returned. This answer is not verified.";
            ui.sources.appendChild(item);
        }

    }

    // Headings for the "as stored" table: readable words, with the stored
    // field name kept in each heading's tooltip for traceability.
    const FIELD_LABELS = {
        source_url: "Source", acs_vintage: "Census survey years", geoid: "Census area ID",
        margin_of_error: "Margin of error (±)", latitude: "Latitude", longitude: "Longitude",
        listing_count: "Mapped listings", measure_label: "Measure", address_basis: "Address from"
    };

    function fieldLabel(key) {
        if (FIELD_LABELS[key]) return FIELD_LABELS[key];
        const text = String(key).replace(/_margin_of_error$/, " margin of error (±)").replaceAll("_", " ").replace(/\bpct\b/g, "%");
        return text.charAt(0).toUpperCase() + text.slice(1);
    }

    // Other queries an answer drew on (residents, jobs, a county benchmark...),
    // each as its own small table, so every figure in the answer has a row.
    function renderEvidence(payload) {
        const box = document.getElementById("answerEvidence");
        if (!box) return;
        box.replaceChildren();
        const items = Array.isArray(payload?.evidence) ? payload.evidence : [];
        box.hidden = !items.length;
        items.forEach((item) => {
            const columns = Array.isArray(item?.supporting_data?.columns) ? item.supporting_data.columns : [];
            const rows = Array.isArray(item?.supporting_data?.rows) ? item.supporting_data.rows : [];
            if (!columns.length || !rows.length) return;
            const section = document.createElement("section");
            const heading = document.createElement("h3");
            heading.textContent = String(item.label || "Supporting evidence");
            const wrap = document.createElement("div");
            wrap.className = "app-table-wrap";
            const table = document.createElement("table");
            const head = document.createElement("thead");
            const headRow = document.createElement("tr");
            columns.forEach((column) => {
                const th = document.createElement("th");
                th.scope = "col";
                th.textContent = String(column);
                headRow.append(th);
            });
            head.append(headRow);
            const body = document.createElement("tbody");
            rows.slice(0, 50).forEach((values) => {
                const tr = document.createElement("tr");
                (Array.isArray(values) ? values : []).forEach((value) => {
                    const td = document.createElement("td");
                    td.textContent = value == null ? "Not available" : String(value);
                    tr.append(td);
                });
                body.append(tr);
            });
            table.append(head, body);
            wrap.append(table);
            section.append(heading, wrap);
            box.append(section);
        });
    }

    function renderSupportingData(payload) {
        const supporting = payload.supporting_data;
        const legacy = Array.isArray(payload.table) ? payload.table : [];
        const columns = Array.isArray(supporting?.columns) && supporting.columns.length
            ? supporting.columns : [payload.table_headers?.label || "Result", payload.table_headers?.value || "Value"];
        const rows = Array.isArray(supporting?.rows) ? supporting.rows : legacy.map((row) => [row.label, row.value]);
        // Where each row's place is (aligned with rows; null when a row is
        // not one place). Clicking the place shows it on the map.
        const locations = Array.isArray(supporting?.locations) ? supporting.locations.map(validPlace) : [];
        const addressColumn = columns.findIndex(column => /^address$/i.test(String(column)));
        ui.heads.replaceChildren();
        ui.rows.replaceChildren();
        const raw = document.getElementById("rawResultsTable");
        const full = document.getElementById("fullResults");
        if (raw && full) {
            raw.replaceChildren();
            const records = Array.isArray(payload.rows) ? payload.rows : [];
            const fields = [...new Set(records.flatMap(row => Object.keys(row)))];
            full.hidden = !records.length;
            full.open = false;
            const header = document.createElement("tr");
            fields.forEach(key => {
                const th = document.createElement("th");
                th.scope = "col";
                th.textContent = fieldLabel(key);
                th.title = `Stored as ${key}`;
                header.append(th);
            });
            const head = document.createElement("thead");
            head.append(header);
            raw.append(head);
            const body = document.createElement("tbody");
            records.forEach((record, index) => {
                const row = document.createElement("tr");
                const place = locations[index];
                fields.forEach(key => {
                    const td = document.createElement("td");
                    const value = record[key];
                    if (key === "address" && place) {
                        td.append(placeButton(value == null ? "Show on map" : String(value), place));
                    } else if (/url$/i.test(key) && validUrl(value)) {
                        const link = document.createElement("a");
                        link.href = validUrl(value);
                        link.target = "_blank";
                        link.rel = "noopener noreferrer";
                        link.textContent = "Open source";
                        td.append(link);
                    } else {
                        td.textContent = value == null ? "Not available" : typeof value === "object" ? JSON.stringify(value) : String(value);
                    }
                    row.append(td);
                });
                body.append(row);
            });
            raw.append(body);
        }

        columns.forEach((column) => {
            const th = document.createElement("th");
            th.scope = "col";
            th.textContent = String(column);
            ui.heads.appendChild(th);
        });
        rows.forEach((values, rowIndex) => {
            if (!Array.isArray(values)) return;
            const tr = document.createElement("tr");
            const place = locations[rowIndex];
            columns.forEach((_, index) => {
                const td = document.createElement("td");
                const text = String(values[index] ?? "Not available");
                if (place && index === 0) {
                    td.append(placeButton(text, place));
                } else if (place && index === addressColumn) {
                    td.append(placeButton(values[index] == null || text === "Not available" ? "Show on map" : text, place));
                } else {
                    td.textContent = text;
                }
                tr.appendChild(td);
            });
            ui.rows.appendChild(tr);
        });
        if (!ui.rows.children.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = columns.length;
            td.textContent = "No supporting values were returned.";
            tr.appendChild(td);
            ui.rows.appendChild(tr);
        }
    }

    // The places an answer is about, as one list: the records behind a count
    // ("43 restaurants" -> those 43), or the places a list answer returned.
    // Each comes straight from the API response; nothing is added or ranked.
    // Past this many, a list stops helping: "461 businesses in Silver Spring"
    // would list 200 ATMs, churches and apartments and ring the whole map.
    // The category dots already show them, so the section stays hidden.
    // Keep equal to MAX_LISTED_PLACES in answers/main.py.
    const MAX_ANSWER_PLACES = 60;

    function metresBetween(a, b) {
        const dy = (a.latitude - b.latitude) * 111320;
        const dx = (a.longitude - b.longitude) * 111320 * Math.cos(a.latitude * Math.PI / 180);
        return Math.hypot(dx, dy);
    }

    function answerPlaces(payload) {
        const details = payload?.listing_details;
        let raw;
        let truncated = false;
        if (Array.isArray(details?.rows) && details.rows.length) {
            truncated = Boolean(details.truncated);
            raw = details.rows.map(record => {
                const place = validPlace(record);
                return place && { ...place, category: record.category, geoid: record.geoid };
            });
        } else {
            raw = (Array.isArray(payload?.supporting_data?.locations) ? payload.supporting_data.locations : []).map(validPlace);
        }
        // The same place can come from two sources (a business listing and
        // a venue record): one entry per name within ~75 m of each other.
        const places = [];
        raw.filter(Boolean).forEach(place => {
            const name = place.name.trim();
            const twin = name && places.find(seen => seen.name.trim().toLowerCase() === name.toLowerCase()
                && metresBetween(seen, place) < 75);
            if (twin) {
                ["address", "opening_hours", "website", "phone", "category"].forEach(key => { if (!twin[key] && place[key]) twin[key] = place[key]; });
                return;
            }
            places.push({ ...place, name, unnamed: !name });
        });
        if (truncated || places.length > MAX_ANSWER_PLACES) return { places: [], truncated };
        places.forEach(place => {
            if (place.unnamed) place.name = `Unnamed ${prettyCategory(place.category).toLowerCase() || "listing"}`;
        });
        return { places, truncated: false };
    }

    const PLACES_SHOWN_FIRST = 6;
    let answerPlaceList = [];

    function prettyCategory(value) {
        const text = String(value || "").replaceAll("_", " ").trim();
        return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
    }

    function placeItem(place) {
        const item = document.createElement("li");
        item.append(placeButton(place.name, place));
        const meta = document.createElement("span");
        meta.className = "answer-place-meta";
        meta.textContent = [prettyCategory(place.category), place.address || "No street address listed"].filter(Boolean).join(" · ");
        item.append(meta);
        if (place.opening_hours) {
            const hours = document.createElement("span");
            hours.className = "answer-place-hours";
            hours.textContent = `Hours as listed: ${readableHours(place.opening_hours).join("; ")}`;
            item.append(hours);
        }
        if (place.website || place.phone) {
            const links = document.createElement("span");
            links.className = "answer-place-links";
            if (place.website) {
                const site = document.createElement("a");
                site.href = place.website;
                site.target = "_blank";
                site.rel = "noopener noreferrer";
                site.textContent = "Website";
                site.setAttribute("aria-label", `${place.name} website (opens in a new tab)`);
                links.append(site);
            }
            if (place.phone) {
                const call = document.createElement("a");
                call.href = "tel:" + place.phone.replace(/[^\d+]/g, "");
                call.textContent = place.phone;
                links.append(call);
            }
            item.append(links);
        }
        return item;
    }

    function showAnswerPlaces(expanded) {
        const list = element("answerPlacesList");
        const more = element("answerPlacesMore");
        const shown = expanded ? answerPlaceList : answerPlaceList.slice(0, PLACES_SHOWN_FIRST);
        list.replaceChildren(...shown.map(placeItem));
        const hiddenCount = answerPlaceList.length - shown.length;
        more.hidden = answerPlaceList.length <= PLACES_SHOWN_FIRST;
        more.textContent = hiddenCount > 0 ? `Show all ${answerPlaceList.length.toLocaleString()} places` : "Show fewer";
        more.setAttribute("aria-expanded", String(expanded));
    }

    // Lists this short are shown straight away; longer ones start closed.
    const PLACES_OPEN_UP_TO = 3;

    function setAnswerPlacesOpen(open) {
        const toggle = element("answerPlacesToggle");
        element("answerPlacesBody").hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
        toggle.textContent = open ? "Hide the list" : `Show the ${answerPlaceList.length.toLocaleString()} places`;
    }

    function renderAnswerPlaces(payload) {
        const section = element("answerPlaces");
        const { places } = answerPlaces(payload);
        // A to Z, with unnamed listings last.
        answerPlaceList = places.slice().sort((a, b) => (a.unnamed - b.unnamed) || a.name.localeCompare(b.name));
        drawAnswerRings(answerPlaceList);
        element("answerPlacesMap").hidden = !answerRingLayer;
        // Frame the answer's own places rather than the whole Census areas
        // around them, so the rings are as spread out as they can be.
        fitAnswerPlaces();
        section.hidden = !answerPlaceList.length;
        if (section.hidden) return;
        const single = answerPlaceList.length === 1;
        element("answerPlacesMap").textContent = single ? "Show on map" : "Show all on map";
        const openNow = answerPlaceList.length <= PLACES_OPEN_UP_TO;
        element("answerPlacesIntro").textContent = single
            ? "Ringed on the map. Click the name to zoom to it."
            : `The ${answerPlaceList.length.toLocaleString()} mapped places behind this answer are ringed on the map. Click a name in the list to zoom to it.`;
        element("answerPlacesToggle").hidden = openNow;
        showAnswerPlaces(false);
        setAnswerPlacesOpen(openNow);
    }

    // Rings around the answer's places, drawn over the category dots so the
    // link between the answer and the map is visible without clicking.
    function drawAnswerRings(places) {
        const note = element("legendAnswerPlaces");
        if (answerRingLayer && map) map.removeLayer(answerRingLayer);
        answerRingLayer = null;
        note.hidden = !places.length;
        note.textContent = "";
        if (!map || !places.length) return;
        answerRingLayer = L.featureGroup().addTo(map);
        places.forEach(place => {
            const latlng = [place.latitude, place.longitude];
            const halo = L.circleMarker(latlng, {
                pane: "businessPane", interactive: false, className: "answer-ring-halo",
                color: "#152019", fill: false, opacity: 1
            }).addTo(answerRingLayer);
            const popup = document.createElement("div");
            const title = document.createElement("strong");
            title.textContent = place.name;
            popup.append(title, ...placeFacts(place));
            // Bright yellow with a dark outline: no category dot, area shading
            // or boundary uses it, and it reads on light and dark tiles.
            const ring = L.circleMarker(latlng, {
                pane: "businessPane", bubblingMouseEvents: false, className: "answer-ring",
                color: ANSWER_RING_COLOR, fillColor: ANSWER_RING_COLOR, fillOpacity: 0.15
            }).bindPopup(popup).addTo(answerRingLayer);
            ring.halo = halo;
        });
        sizeAnswerRings();
        const swatch = document.createElement("span");
        swatch.className = "map-ring-swatch";
        swatch.setAttribute("aria-hidden", "true");
        note.append(swatch, `Ringed: ${places.length.toLocaleString()} ${places.length === 1 ? "place" : "places"} from your answer`);
    }

    // Rings sit well outside the 6px category dot in a colour no dot uses,
    // with a dark outline so they read on any tile or shading. Zoomed out,
    // many rings overlap, so they shrink a little but stay bold.
    function sizeAnswerRings() {
        if (!map || !answerRingLayer) return;
        const zoom = map.getZoom();
        const close = zoom >= 15;
        const radius = zoom >= 17 ? 14 : close ? 12 : 10.5;
        const weight = close ? 4 : 3.5;
        answerRingLayer.eachLayer(layer => {
            if (!layer.halo) return;
            layer.setRadius(radius).setStyle({ weight, opacity: 1 });
            layer.halo.setRadius(radius).setStyle({ weight: weight + 3, opacity: 0.95 });
        });
    }

    function fitAnswerPlaces() {
        if (!map || !answerRingLayer) return false;
        const bounds = answerRingLayer.getBounds();
        if (!bounds.isValid()) return false;
        // Leaflet ignores a new view while a zoom animation is running
        // (e.g. the area highlight's), so frame the places once it ends.
        if (map._animatingZoom) {
            map.once("zoomend", fitAnswerPlaces);
            return true;
        }
        map.invalidateSize();
        // Instant: this runs again when the layout settles, and a second
        // fit during an animated zoom cancels both.
        map.fitBounds(bounds.pad(0.15), { maxZoom: 16, animate: false });
        return true;
    }

    function showAllAnswerPlaces() {
        if (!map || !answerRingLayer) return;
        const bounds = answerRingLayer.getBounds();
        if (!bounds.isValid()) return;
        element("map")?.scrollIntoView({ behavior: "smooth", block: "center" });
        map.closePopup();
        map.fitBounds(bounds.pad(0.2), { maxZoom: 17 });
    }

    function renderStatistic(payload) {
        const section = element("answerStatistic");
        section.hidden = true;
        if (!Number.isInteger(payload.statistic?.value) || payload.statistic.value < 0) return;
        element("statisticValue").textContent = payload.statistic.value.toLocaleString();
        element("statisticLabel").textContent = String(payload.statistic.label || "Returned count");
        // Keep the definition/scope in the answer rather than drawing a chart
        // that implies more information than this one returned estimate.
        section.hidden = false;
    }

    // The yearly chart is drawn at the container's real width, so its text
    // stays 12px on a phone instead of shrinking with a scaled viewBox.
    let currentTrend = null;
    const SVG_NS = "http://www.w3.org/2000/svg";

    function svgNode(name, attributes) {
        const node = document.createElementNS(SVG_NS, name);
        Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, String(value)));
        return node;
    }

    function niceCeiling(value) {
        if (value <= 0) return 1;
        const power = 10 ** Math.floor(Math.log10(value));
        const step = [1, 2, 2.5, 5, 10].find((factor) => factor * power >= value);
        return step * power;
    }

    function usableTrend(visual) {
        const points = visual?.points;
        return visual?.kind === "line" && Array.isArray(points) && points.length >= 3
            && points.every((point) => Number.isFinite(point.value) && point.value >= 0
                && typeof point.label === "string" && typeof point.display === "string");
    }

    function trendReading(point) {
        return `${point.label}: ${point.display}${point.partial ? " (not a full year)" : ""}`;
    }

    function drawTrend() {
        const visual = currentTrend;
        const box = ui.trendChart;
        box.replaceChildren();
        if (!visual) return;
        const points = visual.points;
        const width = Math.max(260, Math.round(box.clientWidth || 560));
        const height = 190;
        const margin = { top: 22, right: 20, bottom: 26, left: 20 };
        const plotWidth = width - margin.left - margin.right;
        const plotHeight = height - margin.top - margin.bottom;
        // The grid tops out a little above the highest returned value. The
        // grid carries no numbers: every figure a reader sees on this chart
        // is a returned value, never a rounded axis step.
        const top = niceCeiling(Math.max(...points.map((point) => point.value)));
        const x = (index) => margin.left + (points.length === 1 ? plotWidth / 2 : plotWidth * index / (points.length - 1));
        const y = (value) => margin.top + plotHeight * (1 - value / top);

        const svg = svgNode("svg", { width, height, viewBox: `0 0 ${width} ${height}`, class: "answer-trend-svg",
            role: "img", tabindex: 0 });
        svg.setAttribute("aria-label", `${visual.title}, ${points[0].label} to ${points[points.length - 1].label}. `
            + "Use the left and right arrow keys to read each year. Every value is also in the supporting data table.");

        [0, top / 2, top].forEach((tick) => {
            svg.appendChild(svgNode("line", { x1: margin.left, x2: width - margin.right, y1: y(tick), y2: y(tick),
                class: tick === 0 ? "trend-baseline" : "trend-grid" }));
        });

        const labelEvery = Math.max(1, Math.ceil(points.length / Math.max(2, Math.floor(plotWidth / 56))));
        points.forEach((point, index) => {
            const last = index === points.length - 1;
            if (index % labelEvery !== 0 && !last) return;
            if (!last && index !== 0 && points.length - 1 - index < labelEvery / 2) return;
            const label = svgNode("text", { x: x(index), y: height - 8, "text-anchor": index === 0 ? "start" : last ? "end" : "middle",
                class: "trend-axis" });
            label.textContent = point.label;
            svg.appendChild(label);
        });

        // Solid between full years, dashed into or out of a partial one.
        for (let index = 1; index < points.length; index += 1) {
            const partial = points[index - 1].partial || points[index].partial;
            svg.appendChild(svgNode("line", { x1: x(index - 1), y1: y(points[index - 1].value), x2: x(index),
                y2: y(points[index].value), class: partial ? "trend-line trend-line-partial" : "trend-line" }));
        }

        const crosshair = svgNode("line", { y1: margin.top, y2: margin.top + plotHeight, class: "trend-crosshair" });
        svg.appendChild(crosshair);
        // Direct labels on the highest year and the latest year only.
        const highest = points.reduce((best, point, index) => (point.value > points[best].value ? index : best), 0);
        [...new Set([highest, points.length - 1])].forEach((index) => {
            const anchor = index === 0 ? "start" : index === points.length - 1 ? "end" : "middle";
            const label = svgNode("text", { x: x(index) + (anchor === "end" ? 6 : anchor === "start" ? -6 : 0),
                y: y(points[index].value) - 10, "text-anchor": anchor, class: "trend-value" });
            label.textContent = points[index].display;
            svg.appendChild(label);
        });

        const markers = points.map((point, index) => {
            const marker = svgNode("circle", { cx: x(index), cy: y(point.value), r: 4,
                class: point.partial ? "trend-point trend-point-partial" : "trend-point" });
            svg.appendChild(marker);
            return marker;
        });

        let active = points.length - 1;
        const select = (index) => {
            active = Math.min(points.length - 1, Math.max(0, index));
            crosshair.setAttribute("x1", x(active));
            crosshair.setAttribute("x2", x(active));
            markers.forEach((marker, markerIndex) => marker.classList.toggle("is-active", markerIndex === active));
            ui.trendReadout.textContent = trendReading(points[active]);
        };
        const hit = svgNode("rect", { x: margin.left - 12, y: 0, width: plotWidth + 24, height, class: "trend-hit" });
        const fromPointer = (event) => {
            const bounds = svg.getBoundingClientRect();
            const offset = event.clientX - bounds.left - margin.left;
            select(Math.round(offset / plotWidth * (points.length - 1)));
        };
        hit.addEventListener("pointermove", fromPointer);
        hit.addEventListener("pointerdown", fromPointer);
        svg.addEventListener("keydown", (event) => {
            if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
                event.preventDefault();
                select(active + (event.key === "ArrowRight" ? 1 : -1));
            }
        });
        svg.appendChild(hit);
        box.appendChild(svg);
        select(active);
    }

    function renderTrend(visual) {
        currentTrend = visual;
        ui.visualTitle.textContent = String(visual.title);
        ui.trendChart.hidden = false;
        ui.trendReadout.hidden = false;
        ui.visualNote.textContent = visual.note ? String(visual.note) : "";
        ui.visualNote.hidden = !visual.note;
        drawTrend();
        // The answer panel may only just have been laid out; draw again at its settled width.
        requestAnimationFrame(drawTrend);
    }

    let trendResizeFrame = 0;
    window.addEventListener("resize", () => {
        if (!currentTrend) return;
        cancelAnimationFrame(trendResizeFrame);
        trendResizeFrame = requestAnimationFrame(drawTrend);
    });

    function renderVisual(visual) {
        currentTrend = null;
        ui.trendChart.hidden = true;
        ui.trendChart.replaceChildren();
        ui.trendReadout.hidden = true;
        ui.visualNote.hidden = true;
        ui.visualItems.hidden = false;
        if (usableTrend(visual)) {
            ui.visualItems.replaceChildren();
            ui.visualItems.hidden = true;
            ui.visual.hidden = false;
            renderTrend(visual);
            return;
        }
        const items = visual?.items;
        const max = visual?.scale_max;
        const usable = Array.isArray(items) && items.length >= 2 && Number.isFinite(max) && max > 0
            && items.every((item) => Number.isFinite(item.value) && item.value >= 0 && item.value <= max);
        ui.visual.hidden = !usable;
        ui.visualItems.replaceChildren();
        if (!usable) return;
        ui.visualTitle.textContent = String(visual.title);
        items.forEach((item) => {
            const li = document.createElement("li");
            const label = document.createElement("span");
            label.textContent = String(item.label);
            const value = document.createElement("strong");
            value.textContent = String(item.display);
            const track = document.createElement("div");
            track.className = "answer-bar-track";
            track.setAttribute("aria-hidden", "true");
            const fill = document.createElement("div");
            fill.className = "answer-bar-fill";
            fill.style.width = `${100 * item.value / max}%`;
            track.appendChild(fill);
            li.append(label, value, track);
            ui.visualItems.appendChild(li);
        });
    }

    // How close a click has to land on a dot to count as clicking it. A
    // 6px dot is a small target, so we allow a little slack.
    const DOT_HIT_RADIUS = 11;

    function pointInRing(x, y, ring) {
        let inside = false;
        for (let i = 0, n = ring.length, j = n - 1; i < n; j = i++) {
            const [x1, y1] = ring[i];
            const [x2, y2] = ring[j];
            if ((y1 > y) !== (y2 > y) && x < ((x2 - x1) * (y - y1)) / (y2 - y1) + x1) {
                inside = !inside;
            }
        }
        return inside;
    }

    function pointInGeometry(lng, lat, geom) {
        if (!geom) return false;
        const polys = geom.type === "MultiPolygon" ? geom.coordinates : [geom.coordinates];
        return polys.some((poly) =>
            pointInRing(lng, lat, poly[0]) &&
            !poly.slice(1).some((hole) => pointInRing(lng, lat, hole))
        );
    }

    function nearestBusiness(latlng) {
        if (!businessPoints.length) return null;
        const origin = map.latLngToContainerPoint(latlng);
        let best = null;
        let bestDistance = DOT_HIT_RADIUS;
        businessPoints.forEach((b) => {
            if (hiddenBusinessGroups.has(b.key)) return;
            const p = map.latLngToContainerPoint([b.lat, b.lng]);
            const d = Math.hypot(p.x - origin.x, p.y - origin.y);
            if (d <= bestDistance) {
                bestDistance = d;
                best = b;
            }
        });
        return best;
    }

    function tractAt(latlng) {
        for (const [geoid, geom] of tractGeometryByGeoid) {
            if (pointInGeometry(latlng.lng, latlng.lat, geom)) return geoid;
        }
        return null;
    }

    function handleMapClick(event) {
        const business = nearestBusiness(event.latlng);
        if (business) {
            L.popup()
                .setLatLng([business.lat, business.lng])
                .setContent(businessPopupContent(business.point, business.group))
                .openOn(map);
            return;
        }

        const geoid = tractAt(event.latlng);
        if (!geoid) return;

        // Clicking an area selects it, the same as an answer highlighting it,
        // so the map is explorable without asking a question first.
        activeGeoids = new Set([geoid]);
        highlightScope = "selection";
        updateHighlights({ keepView: true });
        refreshLegendForSelection();

        L.popup()
            .setLatLng(event.latlng)
            .setContent(tractPopupContent(geoid, tractPropsByGeoid.get(geoid) || {}))
            .openOn(map);
    }


    function baseTractStyle() {
        return {
            color: "#40634b",
            weight: 1,
            fillColor: "#9fbea6",
            fillOpacity: 0.32
        };
    }

    function updateHighlights(options) {
        if (!map) return;
        const keepView = Boolean(options && options.keepView);
        if (boundaryLayer) boundaryLayer.setStyle({
            color: highlightScope === "boundary" ? "#b9422a" : "#1d3326",
            weight: 3, dashArray: highlightScope === "boundary" ? null : "6 4",
            fill: highlightScope === "boundary", fillColor: "#ff795f", fillOpacity: 0.2
        });
        element("map").dataset.answerScope = highlightScope;

        const selectedLayers = [];

        tractLayersByGeoid.forEach((layers, geoid) => {
            const selected = activeGeoids.has(geoid);

            layers.forEach((layer) => {
                layer.setStyle(
                    selected
                        ? (highlightScope === "area"
                            ? {
                                color: "#c98a5e",
                                weight: 1,
                                fillColor: "#f3b98f",
                                fillOpacity: 0.38
                            }
                            : {
                                color: "#b9422a",
                                weight: 3,
                                fillColor: "#ff795f",
                                fillOpacity: 0.68
                            })
                        : baseTractStyle()
                );

                if (selected) {
                    if (highlightScope !== "area") layer.bringToFront();
                    selectedLayers.push(layer);
                }
            });
        });

        if (keepView) return;

        if (selectedLayers.length && highlightScope !== "area") {
            const bounds = L.featureGroup(selectedLayers).getBounds();
            if (bounds.isValid()) {
                map.fitBounds(bounds.pad(0.25), { maxZoom: 13 });
            }
        } else if (highlightScope === "area" || highlightScope === "boundary") {
            fitToBoundary();
        }
    }

    function drawBoundary(geojson) {
        if (!map || geojson?.type !== "FeatureCollection") return;

        if (boundaryLayer) map.removeLayer(boundaryLayer);

        boundaryLayer = L.geoJSON(geojson, {
            interactive: false,
            style: {
                color: "#1d3326",
                weight: 3,
                opacity: 0.9,
                dashArray: "6 4",
                fill: false
            }
        }).addTo(map);

        fitToBoundary();
    }


    function fitToBoundary() {
        if (!map || !boundaryLayer) return;
        const bounds = boundaryLayer.getBounds();
        if (!bounds.isValid()) return;
        if (!map.getContainer().clientWidth) return;

        // Leaflet measures the container to work out the zoom. The map card
        // is laid out after the script runs, so on first paint it can measure
        // a box far smaller than the real one and zoom all the way out to
        // "fit" Silver Spring. invalidateSize re-measures before we fit.
        map.invalidateSize();
        map.fitBounds(bounds.pad(0.08));
    }


    // Index each drawn tract by geoid (for highlighting and popups).
    function registerTract(feature, layer) {
                const geoid = feature.properties?.geoid;
                if (geoid === undefined || geoid === null) return;

                const id = String(geoid); // Preserve leading zeroes.
                const layers = tractLayersByGeoid.get(id) || [];
                layers.push(layer);
                tractLayersByGeoid.set(id, layers);

                const props = feature.properties || {};
                const placeNames = Array.isArray(props.place_names) ? props.place_names : [];
                placeNamesByGeoid.set(id, placeNames);
                // "Census Tract 7025.01" means nothing to someone standing in
                // it. Lead with what the place is called and keep the tract as
                // the reference, which is what the figures are published for.
                const tractLabel = String(props.tract_name || "Census tract").split(";")[0].trim();

                tractPropsByGeoid.set(id, props);
                tractGeometryByGeoid.set(id, feature.geometry);


            }

    // An answer about an area just outside Silver Spring highlights tracts
    // the default map does not draw: fetch just those outlines and add them.
    let extraTractLayer = null;
    const extraTractsRequested = new Set();
    async function ensureTracts(geoids) {
        if (!map || demoMode) return;
        const missing = geoids.map(String).filter(g => !tractLayersByGeoid.has(g) && !extraTractsRequested.has(g));
        if (!missing.length) return;
        missing.forEach(g => extraTractsRequested.add(g));
        try {
            const geojson = await requestJson(`/tracts?geoids=${missing.join(",")}`, {}, LAYER_TIMEOUT_MS);
            if (geojson?.type !== "FeatureCollection" || !Array.isArray(geojson.features) || !geojson.features.length) return;
            if (!extraTractLayer) extraTractLayer = L.layerGroup().addTo(map);
            L.geoJSON(geojson, { style: baseTractStyle, interactive: false, onEachFeature: registerTract }).addTo(extraTractLayer);
            updateHighlights({ keepView: false });
        } catch (error) {
            missing.forEach(g => extraTractsRequested.delete(g));
            console.warn("CivicLens could not load the outline of an answer area:", error);
        }
    }

    function drawTracts(geojson) {
        if (!map) return;

        if (geojson?.type !== "FeatureCollection" || !Array.isArray(geojson.features)) {
            throw new Error("/tracts did not return a GeoJSON FeatureCollection.");
        }

        if (tractLayer) map.removeLayer(tractLayer);
        tractLayersByGeoid.clear();

        tractLayer = L.geoJSON(geojson, {
            style: baseTractStyle,
            // Clicks are handled once, on the map. Letting each layer claim
            // its own means whichever happens to be on top wins, and the
            // business dots sit on top of every tract.
            interactive: false,

            onEachFeature: registerTract
        }).addTo(map);

        updateHighlights();
    }


    function tractPopupContent(id, props) {
                const placeNames = Array.isArray(props.place_names) ? props.place_names : [];
                const tractLabel = String(props.tract_name || "Census tract").split(";")[0].trim();

                const popup = document.createElement("div");

                const title = document.createElement("strong");
                title.textContent = placeNames.length
                    ? placeNames.slice(0, 3).join(" · ")
                    : String(props.area_label || tractLabel);
                popup.append(title);

                if (placeNames.length > 3) {
                    const more = document.createElement("div");
                    more.className = "popup-group";
                    more.textContent = `and ${placeNames.length - 3} more`;
                    popup.append(more);
                }

                const facts = document.createElement("div");
                facts.className = "popup-facts";
                const bits = [];
                if (Number.isFinite(Number(props.population_count))) {
                    bits.push(`${Number(props.population_count).toLocaleString()} residents`);
                }
                // 250001 is the Census ceiling, not an income. Never show it.
                const income = Number(props.median_income);
                if (Number.isFinite(income) && income > 0 && income < 250001) {
                    bits.push(`median income $${income.toLocaleString()}`);
                }
                facts.textContent = bits.join(" · ");
                if (bits.length) popup.append(facts);

                const code = document.createElement("div");
                code.className = "popup-group";
                code.textContent = placeNames.length || props.area_label ? tractLabel : `GEOID ${id}`;
                popup.append(code);

                return popup;
    }

    // 91 raw OpenStreetMap categories is too many to colour individually, so
    // they collapse into six buckets a person can hold in their head. Order
    // matters: the first match wins.
    const BUSINESS_GROUPS = [
        {
            key: "food",
            label: "Food & drink",
            color: "#c2452d",
            test: /restaurant|cafe|coffee|fast.?food|bar\b|pub|bakery|ice.?cream|alcohol|beverage|deli|food/i
        },
        {
            key: "shop",
            label: "Shops & groceries",
            color: "#d98a1f",
            test: /grocer|supermarket|convenience|clothes|shoe|book|pet|florist|gift|hardware|paint|furniture|jewel|tobacco|variety|shop|store|market/i
        },
        {
            key: "service",
            label: "Personal & professional services",
            color: "#2f7699",
            test: /hairdress|beauty|barber|nail|spa|bank|atm|insurance|estate|laundry|dry.?clean|repair|tattoo|dentist|doctor|pharmac|clinic|optic|veterinar|storage|copyshop|travel/i
        },
        {
            key: "civic",
            label: "Community & civic",
            color: "#6b4f9e",
            test: /worship|church|school|college|university|library|social|communit|fire.?station|police|theatre|cinema|arts|museum|townhall|public.?bookcase|kindergarten|childcare/i
        },
        {
            key: "transport",
            label: "Transport & parking",
            color: "#3f7d4f",
            test: /parking|fuel|charging|bicycle|bus|taxi|car.?rental|car.?sharing|station/i
        }
    ];
    const OTHER_GROUP = { key: "other", label: "Everything else", color: "#6f6f6f" };

    function businessGroup(category, storedGroup) {
        const text = String(category || "");
        if (storedGroup === "food and drink") return BUSINESS_GROUPS.find(g => g.key === "food");
        if (storedGroup === "retail") return BUSINESS_GROUPS.find(g => g.key === "shop");
        if (storedGroup) return BUSINESS_GROUPS.filter(g => !["food", "shop"].includes(g.key)).find(g => g.test.test(text)) || OTHER_GROUP;
        return BUSINESS_GROUPS.find((g) => g.test.test(text)) || OTHER_GROUP;
    }

    function refreshLegendForSelection() {
        if (!businessDataLoaded) return;

        // An answer about one district should not sit next to a legend
        // counting the whole town, so the counts follow the highlight.
        const scoped = highlightScope === "selection" && activeGeoids.size;
        const points = scoped
            ? businessPoints.filter((p) => activeGeoids.has(p.geoid))
            : businessPoints;

        const counts = {};
        const detail = {};
        points.forEach((p) => {
            counts[p.key] = (counts[p.key] || 0) + 1;
            detail[p.key] = detail[p.key] || {};
            detail[p.key][p.category] = (detail[p.key][p.category] || 0) + 1;
        });
        drawBusinessLegend(counts, points.length, scoped, detail);
    }


    function describeGroup(breakdown) {
        // "Food & drink: 38" next to an answer saying "34 restaurants" reads
        // like a contradiction until you can see the bucket's contents.
        if (!breakdown) return "";
        return Object.entries(breakdown)
            .sort((a, b) => b[1] - a[1])
            .map(([name, n]) => `${name} ${n}`)
            .join(", ");
    }


    function applyBusinessFilters() {
        if (businessLayer) businessPoints.forEach(point => {
            if (hiddenBusinessGroups.has(point.key)) businessLayer.removeLayer(point.marker);
            else businessLayer.addLayer(point.marker);
        });
        if (map) map.closePopup();
        refreshLegendForSelection();
    }

    function syncBusinessFilterControls() {
        element("legendCategories").querySelectorAll("[data-map-group]").forEach(row => {
            const visible = !hiddenBusinessGroups.has(row.dataset.mapGroup);
            row.querySelector("input").checked = visible;
            row.classList.toggle("is-hidden", !visible);
        });
        const all = element("allMapCategories");
        all.checked = hiddenBusinessGroups.size === 0;
        all.indeterminate = hiddenBusinessGroups.size > 0 && hiddenBusinessGroups.size < BUSINESS_GROUPS.length + 1;
    }

    function initBusinessLegend() {
        const container = element("legendCategories");
        [...BUSINESS_GROUPS, OTHER_GROUP].forEach(group => {
            const row = document.createElement("label");
            row.className = "map-legend-row";
            row.dataset.mapGroup = group.key;
            const checkbox = document.createElement("input");
            checkbox.type = "checkbox";
            checkbox.checked = true;
            checkbox.setAttribute("aria-label", group.label);
            const dot = document.createElement("span");
            dot.className = "map-legend-dot";
            dot.style.background = group.color;
            dot.setAttribute("aria-hidden", "true");
            const label = document.createElement("span");
            label.className = "map-legend-label";
            label.textContent = { service: "Services", civic: "Community", transport: "Transport", other: "Other places" }[group.key] || group.label;
            const count = document.createElement("span");
            count.className = "map-legend-count";
            count.textContent = "—";
            row.append(checkbox, dot, label, count);
            checkbox.addEventListener("change", () => {
                if (checkbox.checked) hiddenBusinessGroups.delete(group.key);
                else hiddenBusinessGroups.add(group.key);
                syncBusinessFilterControls();
                applyBusinessFilters();
            });
            container.append(row);
        });
        element("allMapCategories").addEventListener("change", event => {
            hiddenBusinessGroups.clear();
            if (!event.target.checked) [...BUSINESS_GROUPS, OTHER_GROUP].forEach(group => hiddenBusinessGroups.add(group.key));
            syncBusinessFilterControls();
            applyBusinessFilters();
        });
    }

    function drawBusinessLegend(counts, total, scoped, detail) {
        element("legendScope").textContent = scoped ? "In selected areas" : "All mapped areas";
        element("legendCategories").querySelectorAll("[data-map-group]").forEach(row => {
            const key = row.dataset.mapGroup;
            const count = counts[key] || 0;
            row.querySelector(".map-legend-count").textContent = String(count);
            row.title = `${[...BUSINESS_GROUPS, OTHER_GROUP].find(group => group.key === key).label}: ${describeGroup(detail[key]) || "No mapped listings in this area"}`;
        });
        syncBusinessFilterControls();
        const visible = Object.entries(counts).reduce((sum, [key, count]) => sum + (hiddenBusinessGroups.has(key) ? 0 : count), 0);
        element("legendCount").textContent = hiddenBusinessGroups.size ? `${visible} of ${total} places shown` : `${total} mapped places`;
    }


    function drawBusinesses(payload) {
    if (!map) return;

    const points = Array.isArray(payload) ? payload : payload?.businesses;

    if (!Array.isArray(points)) {
        throw new Error("/businesses did not return a point array.");
    }

        if (businessLayer) map.removeLayer(businessLayer);
        businessLayer = L.layerGroup().addTo(map);
        const canvas = L.canvas({ pane: "businessPane" });
        const counts = {};
        let drawn = 0;
        businessPoints = [];

        points.forEach((point) => {
            const latitude = Number(point?.latitude);
            const longitude = Number(point?.longitude);

            if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) return;

            const group = businessGroup(point?.category, point?.category_group);
            counts[group.key] = (counts[group.key] || 0) + 1;

            const pin = L.circleMarker([latitude, longitude], {
                renderer: canvas,
                pane: "businessPane",
                interactive: false,
                radius: 6,
                color: "#ffffff",
                weight: 1.5,
                fillColor: group.color,
                fillOpacity: 0.95
            });

            pin.addTo(businessLayer);
            businessPoints.push({
                geoid: String(point?.geoid ?? ""),
                key: group.key,
                category: String(point?.category || "uncategorised"),
                lat: latitude,
                lng: longitude,
                point,
                group,
                marker: pin
            });
            drawn += 1;
        });

        businessDataLoaded = true;
        applyBusinessFilters();
    }


    function businessPopupContent(point, group) {
            const popup = document.createElement("div");
            const title = document.createElement("strong");
            title.textContent = String(point.name || "Business");

            const category = document.createElement("div");
            category.className = "popup-facts";
            const raw = String(point.category || "").trim();
            const pretty = raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : "Category not recorded";
            category.textContent = `${pretty} · ${group.label}`;

            // Say where it is in words. The tract code is the reference the
            // figures are published under, not something to lead with.
            const where = document.createElement("div");
            where.className = "popup-group";
            const names = placeNamesByGeoid.get(String(point?.geoid ?? "")) || [];
            where.textContent = names.length
                ? `in ${names.slice(0, 2).join(" · ")}`
                : "Silver Spring, Maryland";

            popup.append(title, category, where, ...placeFacts(validPlace(point) || {}));
            return popup;
    }

    // A place the answer listed, if it has usable coordinates.
    function validPlace(value) {
        if (!value || typeof value !== "object") return null;
        const latitude = Number(value.latitude);
        const longitude = Number(value.longitude);
        if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) return null;
        return {
            name: typeof value.name === "string" ? value.name : "",
            address: typeof value.address === "string" && value.address.trim() ? value.address.trim() : "",
            address_basis: value.address_basis,
            latitude,
            longitude,
            source_url: value.source_url,
            opening_hours: typeof value.opening_hours === "string" ? value.opening_hours.trim() : "",
            website: validUrl(value.website) || "",
            phone: typeof value.phone === "string" ? value.phone.trim() : ""
        };
    }

    // OpenStreetMap hours syntax, made readable without reinterpreting it:
    // "Mo-Fr 11:00-21:00; Sa,Su 12:00-22:00" -> one line per rule, day names spelled out.
    function readableHours(hours) {
        const days = { Mo: "Mon", Tu: "Tue", We: "Wed", Th: "Thu", Fr: "Fri", Sa: "Sat", Su: "Sun", PH: "Holidays" };
        if (hours === "24/7") return ["Open 24 hours, every day"];
        return hours.split(";").map(rule => rule.trim()).filter(Boolean)
            // A rule that starts with a time names no days, which means every day.
            .map(rule => /^\d/.test(rule) ? `Every day ${rule}` : rule)
            .map(rule => rule.replace(/\b(Mo|Tu|We|Th|Fr|Sa|Su|PH)\b/g, day => days[day]).replace(/,(?=\S)/g, ", "));
    }

    // The Google Maps link opens the place's own listing, not a bare point:
    // "name, street address" searched around the dot picks out that branch
    // (the McDonald's on Colesville Road, not another one). Checked in Google
    // Maps on Dec 2 until Google started rate-limiting: of 73 places, 68
    // opened the right listing (most within 30 m) and 5 opened one 2-3 km
    // away; those 5, and places without an address that were not checked,
    // open a pin at the dot instead. A plain link: no API key.
    // Results of checking the links in Google Maps (page/gmaps-checks.json):
    // places whose search opened the wrong listing, and places without an
    // address whose search was confirmed right.
    const gmapsPins = new Set();
    const gmapsVerified = new Set();
    fetch("gmaps-checks.json?v=1").then(r => r.ok ? r.json() : null).then(doc => {
        (doc?.pin || []).forEach(url => gmapsPins.add(url));
        (doc?.verified || []).forEach(url => gmapsVerified.add(url));
    }).catch(() => {});

    function googleMapsUrl(place) {
        const name = typeof place.name === "string" ? place.name.trim() : "";
        const lat = Number(place.latitude), lng = Number(place.longitude);
        const pin = `https://www.google.com/maps/search/?api=1&query=${lat},${lng}`;
        // Every search is anchored on the dot, so Google looks there first and
        // the map opens on the right spot even when it shows a short list.
        const near = (text, zoom) => `https://www.google.com/maps/search/${encodeURIComponent(text)}/@${lat},${lng},${zoom}z`;
        if (!name || gmapsPins.has(place.source_url)) return pin;
        if (place.address) {
            // Some addresses have no town ("8525 Georgia Avenue"): Georgia
            // Avenue also runs through Washington, so add it.
            const address = /\b(MD|Maryland)\b/i.test(place.address) ? place.address : `${place.address}, Silver Spring, MD`;
            return near(`${name}, ${address}`, 18);
        }
        // No street address: a name search was wrong about 1 time in 5 when
        // checked, so only confirmed ones search by name; the rest open a pin
        // at the dot, which cannot be the wrong place.
        if (gmapsVerified.has(place.source_url)) return near(`${name}, Silver Spring, MD`, 18);
        return pin;
    }

    // Address line, where it came from, and outbound map links.
    function placeFacts(place) {
        const facts = [];
        const address = document.createElement("div");
        address.className = "popup-address";
        address.textContent = place.address || "No street address in OpenStreetMap";
        facts.push(address);
        if (place.address && place.address_basis === "building") {
            const note = document.createElement("div");
            note.className = "popup-group";
            note.textContent = "Address of the building it is in";
            facts.push(note);
        }
        if (place.opening_hours) {
            const hours = document.createElement("div");
            hours.className = "popup-hours";
            const label = document.createElement("strong");
            label.textContent = "Hours (as mapped; check before visiting)";
            hours.append(label);
            readableHours(place.opening_hours).forEach(line => {
                const row = document.createElement("div");
                row.textContent = line;
                hours.append(row);
            });
            facts.push(hours);
        }
        if (place.website || place.phone) {
            const contact = document.createElement("div");
            contact.className = "popup-links";
            if (place.website) {
                const site = document.createElement("a");
                site.href = place.website;
                site.target = "_blank";
                site.rel = "noopener noreferrer";
                site.textContent = "Website";
                contact.append(site);
            }
            if (place.phone) {
                const call = document.createElement("a");
                call.href = "tel:" + place.phone.replace(/[^\d+]/g, "");
                call.textContent = place.phone;
                contact.append(call);
            }
            facts.push(contact);
        }
        if (Number.isFinite(place.latitude) && Number.isFinite(place.longitude)) {
            const links = document.createElement("div");
            links.className = "popup-links";
            const google = document.createElement("a");
            google.href = googleMapsUrl(place);
            google.target = "_blank";
            google.rel = "noopener noreferrer";
            google.textContent = "Open in Google Maps";
            links.append(google);
            const source = validUrl(place.source_url);
            if (source) {
                const osm = document.createElement("a");
                osm.href = source;
                osm.target = "_blank";
                osm.rel = "noopener noreferrer";
                osm.textContent = "Map record";
                links.append(osm);
            }
            facts.push(links);
        }
        return facts;
    }

    function placeButton(text, place) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "place-link";
        button.textContent = text;
        button.title = "Show on the map";
        button.setAttribute("aria-label", `${text}: show on the map`);
        button.addEventListener("click", () => focusPlace(place));
        return button;
    }

    // Pin the place, centre the map on it and open its details.
    function focusPlace(place) {
        if (!map || !place) return;
        const latlng = [place.latitude, place.longitude];
        if (focusMarker) map.removeLayer(focusMarker);
        const popup = document.createElement("div");
        const title = document.createElement("strong");
        title.textContent = place.name || "Selected place";
        popup.append(title, ...placeFacts(place));
        focusMarker = L.circleMarker(latlng, {
            pane: "businessPane",
            radius: 10,
            color: "#ffffff",
            weight: 3,
            fillColor: "#152019",
            fillOpacity: 1
        }).addTo(map).bindPopup(popup);
        document.getElementById("map")?.scrollIntoView({ behavior: "smooth", block: "center" });
        map.setView(latlng, Math.max(map.getZoom(), 17));
        focusMarker.openPopup();
    }

    function initMap() {
        if (typeof L === "undefined") {
            ui.mapFallback.hidden = false;
            ui.layerStatus.textContent = "Map library unavailable; answers can still be requested.";
            return;
        }

        // scrollWheelZoom off: the map sits mid-page, and scrolling past it
        // otherwise zooms the map instead of the page - which is exactly what
        // a judge will do first. The +/- buttons and double-click still zoom.
        map = L.map("map", { scrollWheelZoom: false })
            .setView([38.9907, -77.0261], 12);

        // Highlighted tracts call bringToFront(), which would otherwise lift
        // the polygon over the business dots and swallow every click on them.
        // Their own pane keeps the dots on top and clickable.
        map.createPane("businessPane");
        map.getPane("businessPane").style.zIndex = 450;

        map.on("click", handleMapClick);
        map.on("zoomend", sizeAnswerRings);

        watchMapSize();

        L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
            maxZoom: 19,
            attribution:
                '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>'
        }).addTo(map);
    }

    async function requestJson(path, options = {}, timeoutMs = 20000) {
        const controller = new AbortController();
        const timer = window.setTimeout(() => controller.abort(), timeoutMs);

        try {
            const response = await fetch(`${API_BASE_URL}${path}`, {
                ...options,
                headers: {
                    Accept: "application/json",
                    ...(options.headers || {})
                },
                signal: controller.signal
            });

            if (!response.ok) {
                throw new Error(`${path} returned HTTP ${response.status}`);
            }

            return await response.json();
        } finally {
            window.clearTimeout(timer);
        }
    }

    // An answer takes about 5-20 seconds (two model calls and a number
    // check). The free server sleeps when idle and takes up to a minute to
    // start, so a question allows for both.
    const ASK_TIMEOUT_MS = 120000;
    // A warm server starts the stream at once. No reply after this long
    // means it is starting up, and the page says so.
    const WAKING_AFTER_MS = 3000;
    const PENDING_SUMMARY = "Here is the data. Writing a short summary and checking every number against it…";
    const PENDING_HEADLINE = "Writing the full answer and checking every number…";
    const ASK_STAGES = {
        waking: "Starting the server. It sleeps when no one has used it for a while, so this first answer can take up to a minute longer…",
        query: "Finding the right data…",
        database: "Looking it up…",
        answer: "Found the data. Writing the answer and checking every number…",
        repair: "Fixing the lookup and trying again…",
        rewrite: "Rewriting so every number matches the data…"
    };

    // Ask through /ask/stream, which reports each step as it happens, one
    // JSON object per line. Falls back to /ask if the server doesn't have it.
    async function askQuestion(question, onStage, context) {
        // A follow-up also sends the earlier questions (stand-alone wording)
        // and their SQL; never earlier answers or numbers.
        const body = context && context.length ? { question, context } : { question };
        const options = {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body)
        };
        const controller = new AbortController();
        const timer = window.setTimeout(() => controller.abort(), ASK_TIMEOUT_MS);
        const waking = window.setTimeout(() => onStage("waking"), WAKING_AFTER_MS);
        try {
            const response = await fetch(`${API_BASE_URL}/ask/stream`, {
                ...options,
                headers: { ...options.headers, Accept: "application/x-ndjson" },
                signal: controller.signal
            }).finally(() => window.clearTimeout(waking));
            if (response.status === 404 || response.status === 405) {
                return await requestJson("/ask", options, ASK_TIMEOUT_MS);
            }
            if (!response.ok || !response.body) {
                throw new Error(`/ask/stream returned HTTP ${response.status}`);
            }
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = "";
            for (;;) {
                const { value, done } = await reader.read();
                buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
                const lines = buffer.split("\n");
                buffer = done ? "" : lines.pop();
                for (const line of lines) {
                    if (!line.trim()) continue;
                    const event = JSON.parse(line);
                    if (event.result) return event.result;
                    if (event.error) throw new Error(event.error);
                    if (event.stage) onStage(event.stage, event.preview);
                }
                if (done) throw new Error("/ask/stream ended without an answer");
            }
        } finally {
            window.clearTimeout(timer);
        }
    }

    function enableDemo(reason) {
        demoMode = true;
        setBanner(
            `DEMO MODE — synthetic polygons, pins, answer, and value. No Census results are shown. ${reason}`,
            "demo"
        );
        drawTracts(demoTracts);
        drawBusinesses(demoBusinesses);
        renderAnswer(demoAnswer);
        ui.layerStatus.textContent =
            "Showing synthetic example layers while the API is unavailable.";
    }

    function watchMapSize() {
        const el = document.getElementById("map");
        if (!el || typeof ResizeObserver === "undefined") return;

        // The map card is below the fold on load, so Leaflet can work out the
        // zoom against a container that has not been laid out yet and settle
        // on a view of half the county. A timer can't fix that - we have to
        // wait until the element actually has a size. Once the user has a
        // selection on screen we stop re-framing, so this never fights them.
        let lastWidth = 0;
        let lastHeight = 0;
        new ResizeObserver((entries) => {
            const { width, height } = entries[0].contentRect;
            if (!width || !height || (width === lastWidth && height === lastHeight)) return;
            lastWidth = width;
            lastHeight = height;
            // The layout settles after an answer renders; frame its places
            // again at the final size rather than the size mid-render.
            if (fitAnswerPlaces()) return;
            if (activeGeoids.size && highlightScope !== "area") {
                if (map) map.invalidateSize();
                return;
            }
            fitToBoundary();
        }).observe(el);
    }

    // Map layers wait as long as a cold start takes, and say why meanwhile.
    const LAYER_TIMEOUT_MS = 90000;

    async function loadLayers() {
        const starting = window.setTimeout(() => {
            ui.layerStatus.hidden = false;
            ui.layerStatus.textContent = "Starting the server (it sleeps when idle). The map data will appear in about a minute.";
        }, WAKING_AFTER_MS);
        const [tracts, businesses, boundary] = await Promise.allSettled([
            requestJson("/tracts", {}, LAYER_TIMEOUT_MS),
            requestJson("/businesses", {}, LAYER_TIMEOUT_MS),
            requestJson("/boundary", {}, LAYER_TIMEOUT_MS)
        ]);
        window.clearTimeout(starting);

        const bothNetworkFailures =
            tracts.status === "rejected" &&
            businesses.status === "rejected" &&
            tracts.reason instanceof TypeError &&
            businesses.reason instanceof TypeError;

        if (bothNetworkFailures) {
            enableDemo(
                "The backend could not be reached (or CORS blocked it). Refresh when it is running."
            );
            return;
        }

        const failures = [];

        if (tracts.status === "fulfilled") {
            try {
                drawTracts(tracts.value);
            } catch (error) {
                failures.push(error.message);
            }
        } else {
            failures.push(tracts.reason.message);
        }

        if (businesses.status === "fulfilled") {
            try {
                drawBusinesses(businesses.value);
            } catch (error) {
                failures.push(error.message);
            }
        } else {
            failures.push(businesses.reason.message);
        }
        if (!businessDataLoaded) element("legendCount").textContent = "Place counts unavailable.";

        // Drawn last so the Silver Spring outline sits above the tract fill,
        // and so it wins the final fitBounds.
        if (boundary.status === "fulfilled") {
            try {
                drawBoundary(boundary.value);
            } catch (error) {
                failures.push(error.message);
            }
        }

        setBanner(
            failures.length
                ? `Some map data could not be loaded: ${failures.join("; ")}`
                : "",
            failures.length ? "warning" : "live"
        );

        ui.layerStatus.hidden = !failures.length;
        ui.layerStatus.textContent = failures.length
            ? "Some map layers could not load; you can still ask a question."
            : "";
    }

    // The question box grows with what's typed (up to its max height), so a
    // long question stays readable. Enter asks; Shift+Enter adds a line.
    function fitQuestionBox() {
        const box = ui.question;
        box.style.height = "auto";
        const max = parseFloat(getComputedStyle(box).maxHeight) || Infinity;
        const height = Math.min(box.scrollHeight + 2, max);
        box.style.height = `${height}px`;
        box.style.overflowY = box.scrollHeight + 2 > max ? "auto" : "hidden";
    }
    ui.question.addEventListener("input", fitQuestionBox);
    window.addEventListener("resize", fitQuestionBox);
    ui.question.addEventListener("keydown", event => {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
            event.preventDefault();
            ui.form.requestSubmit();
        }
    });

    // Phones: the example row scrolls sideways. Hide the edge arrow once the
    // end is reached, and nudge the row a few times after the page loads so
    // it is clear there is more; stop as soon as the user touches it.
    (function examplesScrollHint() {
        const row = document.querySelector(".question-examples-row");
        const scroller = document.querySelector(".question-examples-scroller");
        if (!row || !scroller) return;
        const updateEnd = () => scroller.classList.toggle("at-end",
            row.scrollWidth - row.clientWidth - row.scrollLeft < 8);
        row.addEventListener("scroll", updateEnd, { passive: true });
        window.addEventListener("resize", updateEnd);
        updateEnd();
        if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
        let touched = false, nudges = 0;
        const stop = () => { touched = true; row.classList.remove("is-nudging"); };
        row.addEventListener("animationend", () => row.classList.remove("is-nudging"));
        ["pointerdown", "touchstart", "wheel"].forEach(type => row.addEventListener(type, stop, { passive: true }));
        function nudge() {
            const visible = row.getBoundingClientRect().bottom > 0 && !element("questionExamples").hidden;
            if (touched || nudges >= 3 || row.scrollWidth <= row.clientWidth) return;
            if (visible && row.scrollLeft < 4) {
                // A slide-and-back animation, not a scroll: the row snaps to
                // its chips, so a small scroll would snap straight back.
                nudges += 1;
                row.classList.remove("is-nudging");
                void row.offsetWidth;
                row.classList.add("is-nudging");
            }
            window.setTimeout(nudge, 7000);
        }
        window.setTimeout(nudge, 1800);
    })();

    document.querySelectorAll("[data-question]").forEach(button => {
        button.addEventListener("click", () => {
            ui.question.value = button.dataset.question;
            setAskMode("new"); // an example is a fresh start (already the case when shown)
            fitQuestionBox();
            ui.question.focus();
        });
    });

    function setAnswerLoading(loading) {
        element("answerLoading").hidden = !loading;
        element("answerHeading").textContent = loading ? "Looking for an answer…" : "What the data says";
        element("answerResult").closest("section.app-answer-panel").setAttribute("aria-busy", String(loading));
        document.querySelectorAll("[data-question], .answer-history-open, #askNew").forEach(button => { button.disabled = loading; });
    }

    // The conversation a follow-up builds on: the last few answered
    // questions, each as the stand-alone question it was answered as, with
    // its SQL. The user chooses "Follow up" or "New question" after an answer.
    const THREAD_MAX = 3;
    let thread = [];

    // The conversation on screen, oldest first: each answered question with
    // its whole answer (already in the browser, so reopening one makes no
    // model call). One answer is open at a time, in full, and the map shows
    // it; the others are cards with the question and the written answer.
    let conversation = [];
    let focusIndex = -1;
    let threadId = null;

    function contextUpTo(index) {
        return conversation.slice(0, index + 1).slice(-THREAD_MAX)
            .map(turn => ({ question: turn.shown, sql: turn.payload.sql || null,
                            answer: answerTextOf(turn.payload).slice(0, 400) || null }));
    }

    function answerTextOf(payload) {
        const summary = typeof payload?.summary === "string" ? payload.summary.trim() : "";
        return summary || (typeof payload?.answer === "string" ? payload.answer.trim() : "");
    }

    // The question line of a turn. Inside a conversation, every question
    // after the first is labelled a follow-up (the number and the line
    // joining the turns show what it follows).
    function turnHeader(question, followUp) {
        const header = document.createElement("span");
        header.className = "conversation-question";
        if (followUp) {
            const tag = document.createElement("span");
            tag.className = "conversation-tag";
            tag.textContent = "Follow-up";
            header.append(tag);
        }
        const text = document.createElement("span");
        text.textContent = question;
        header.append(text);
        return header;
    }

    const mapPanel = element("mapPanel");
    const mapHome = mapPanel.parentNode;
    const narrowLayout = window.matchMedia("(max-width: 1100px)");
    narrowLayout.addEventListener("change", () => placeMap());

    // Map filters are shown every time the page loads, on every screen.
    // "Hide" gives the map their space until the page is reloaded; the
    // Filters button on the map brings them back sooner.
    function setFiltersHidden(hidden) {
        mapPanel.classList.toggle("filters-hidden", hidden);
        element("mapFiltersShow").hidden = !hidden;
        element("mapFiltersShow").setAttribute("aria-expanded", String(!hidden));
        element("mapFiltersHide").setAttribute("aria-expanded", String(!hidden));
        if (map) requestAnimationFrame(() => map.invalidateSize());
    }
    element("mapFiltersHide").addEventListener("click", () => {
        setFiltersHidden(true);
        element("mapFiltersShow").focus({ preventScroll: true });
    });
    element("mapFiltersShow").addEventListener("click", () => {
        setFiltersHidden(false);
        element("mapFiltersHide").focus({ preventScroll: true });
    });
    // An earlier version remembered the choice; forget it.
    try { window.localStorage.removeItem("civiclens.mapFilters"); } catch (error) { /* storage unavailable */ }

    // The menu bar stays at the top of the screen; CSS uses its height to pin
    // the map just below it and to stop scrolled-to questions under it.
    function syncHeaderHeight() {
        const header = document.querySelector(".app-header");
        if (header) document.documentElement.style.setProperty("--header-h", `${header.offsetHeight}px`);
    }
    syncHeaderHeight();
    window.addEventListener("resize", syncHeaderHeight);

    // Bring the open question (and its answer) to the top of the screen when
    // it is out of view or low on it, so on wide screens it sits beside the
    // pinned map. Nothing moves when it is already comfortably in view.
    function revealOpenTurn() {
        const target = element("answerFocus").closest("li.conversation-turn") || element("answerHeading");
        if (!target) return;
        const top = target.getBoundingClientRect().top;
        const menu = document.querySelector(".app-header")?.offsetHeight || 0;
        if (top >= menu + 4 && top <= window.innerHeight * 0.55) return;
        const smooth = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        target.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" });
    }

    // pending: the question being answered now, shown last with the live
    // progress and preview under it.
    function renderConversation(pending) {
        const list = element("conversation");
        const focus = element("answerFocus");
        element("answerHome").appendChild(focus);
        mapHome.appendChild(mapPanel); // out of the list before it is rebuilt
        list.replaceChildren();
        const total = conversation.length + (pending ? 1 : 0);
        list.hidden = total === 0;
        // One question is just an answer: no numbers or connecting line.
        list.classList.toggle("is-single", total === 1);
        if (!total) return;
        conversation.forEach((turn, index) => {
            const item = document.createElement("li");
            const open = !pending && index === focusIndex;
            item.className = open ? "conversation-turn is-open" : "conversation-turn";
            if (open) {
                item.append(turnHeader(turn.question, index > 0), focus);
            } else {
                const card = document.createElement("button");
                card.type = "button";
                card.className = "conversation-card";
                card.setAttribute("aria-label", `Open the answer to: ${turn.question}`);
                const text = document.createElement("span");
                text.className = "conversation-answer";
                text.textContent = answerTextOf(turn.payload);
                const more = document.createElement("span");
                more.className = "conversation-open";
                more.textContent = "Show full answer";
                card.append(turnHeader(turn.question, index > 0), text, more);
                card.addEventListener("click", () => focusTurn(index));
                item.appendChild(card);
            }
            list.appendChild(item);
        });
        if (pending) {
            const item = document.createElement("li");
            item.className = "conversation-turn is-open";
            item.append(turnHeader(pending.question, conversation.length > 0), focus);
            list.appendChild(item);
        }
        placeMap();
    }

    // Phones and tablets (one column): the map moves directly under the open
    // answer, so the two are together instead of separated by the rest of
    // the thread and the history. Wide screens keep it pinned on the right.
    function placeMap() {
        const open = element("answerFocus").closest("li.conversation-turn");
        const target = narrowLayout.matches && open ? open : mapHome;
        if (mapPanel.parentNode !== target) {
            target.appendChild(mapPanel);
            if (map) requestAnimationFrame(() => map.invalidateSize());
        }
    }

    // Open an earlier answer in full to look back: the map and data switch
    // to it. The next question still continues from the newest answer, as
    // in any chat.
    function focusTurn(index) {
        if (ui.askButton.disabled || !conversation[index]) return;
        focusIndex = index;
        renderConversation();
        ui.answer.classList.remove("is-pending");
        renderAnswer(conversation[index].payload);
        revealOpenTurn();
    }

    // Mid-conversation the next question continues it ("Continuing from
    // ..." names the newest question) unless the user presses New question.
    // A fresh start shows the example questions instead.
    function askMode() {
        return thread.length ? "follow" : "new";
    }

    function setAskMode(mode) {
        thread = mode === "follow" && conversation.length ? contextUpTo(conversation.length - 1) : [];
        updateAskMode();
    }

    function updateAskMode() {
        const continuing = thread.length > 0;
        element("askContinue").hidden = !continuing;
        // The user's own words, exactly as typed. (A follow-up's stand-alone
        // rewording is still what the API receives as context.)
        const latest = conversation[conversation.length - 1];
        element("askContinueQuestion").textContent = continuing && latest ? latest.question : "";
        element("questionExamples").hidden = continuing;
        ui.question.placeholder = continuing ? "Ask a follow-up…" : "Ask about Silver Spring";
    }

    // New question starts over: the conversation, the answer and the map
    // selection are cleared (the conversation stays in history), the
    // example questions come back, and the question box gets the focus.
    element("askNew").addEventListener("click", () => {
        if (ui.askButton.disabled) return;
        conversation = [];
        focusIndex = -1;
        threadId = null;
        renderConversation();
        ui.answer.classList.remove("is-pending");
        showMessage("Ask a question to see a source-backed answer.");
        activeGeoids = new Set();
        highlightScope = "selection";
        if (focusMarker && map) { map.removeLayer(focusMarker); focusMarker = null; }
        updateHighlights();
        refreshLegendForSelection();
        drawAnswerRings([]);
        setAskMode("new");
        ui.question.value = "";
        fitQuestionBox();
        ui.form.scrollIntoView({ behavior: "auto", block: "start" });
        ui.question.focus({ preventScroll: true });
    });

    // Past questions, kept only in this browser (localStorage): nothing is
    // sent or stored anywhere else. Each entry holds the whole answer as it
    // was shown, so reopening it is instant and makes no model call. The
    // numbers in it came from the database when it was asked; the page says
    // it is a saved copy and that asking again gets the current data.
    const HISTORY_KEY = "civiclens.history.v1";
    const HISTORY_MAX = 20;
    const HISTORY_SHOWN = 5;
    let historyExpanded = false;

    function historyKey(question) {
        return question.trim().replace(/\s+/g, " ").toLowerCase();
    }

    function readHistory() {
        try {
            const items = JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]");
            return Array.isArray(items)
                ? items.filter(item => item && typeof item.question === "string" && item.payload && typeof item.at === "number")
                : [];
        } catch (error) {
            return [];
        }
    }

    function writeHistory(items) {
        // A full browser store drops the oldest answers until the rest fit.
        const kept = items.slice(0, HISTORY_MAX);
        while (kept.length) {
            try {
                window.localStorage.setItem(HISTORY_KEY, JSON.stringify(kept));
                return;
            } catch (error) {
                kept.pop();
            }
        }
        try { window.localStorage.removeItem(HISTORY_KEY); } catch (error) { /* storage unavailable */ }
    }

    // Only real answers are kept: not refusals, errors or the demo.
    function isSavable(payload) {
        const text = typeof payload?.summary === "string" && payload.summary.trim()
            ? payload.summary
            : (typeof payload?.answer === "string" ? payload.answer : "");
        return Boolean(text.trim()) && !payload.coverage;
    }

    function saveToHistory(question, payload, savedThread, savedThreadId) {
        if (demoMode || !isSavable(payload)) return;
        // A follow-up is listed by the stand-alone question it was answered
        // as: "What about Ellsworth?" alone means nothing in a list.
        const shown = (payload.asked || question).trim().replace(/\s+/g, " ");
        const key = historyKey(shown);
        // The same question asked again replaces its earlier copy in the same
        // conversation, or an earlier one-question conversation.
        const existing = readHistory();
        const sizes = {};
        existing.forEach(item => { const id = item.threadId || item.at; sizes[id] = (sizes[id] || 0) + 1; });
        const items = existing.filter(item => historyKey(item.question) !== key
            || (item.threadId !== (savedThreadId || null) && sizes[item.threadId || item.at] > 1));
        items.unshift({ question: shown, at: Date.now(), payload,
                        followUp: Boolean(payload.asked), thread: savedThread,
                        threadId: savedThreadId || null, asked: question.trim() });
        writeHistory(items);
        renderHistory();
    }

    function askedOn(at) {
        const date = new Date(at);
        const sameYear = date.getFullYear() === new Date().getFullYear();
        return date.toLocaleDateString(undefined, sameYear
            ? { month: "short", day: "numeric" }
            : { month: "short", day: "numeric", year: "numeric" });
    }

    // A saved conversation, oldest question first. Entries saved before
    // conversations existed are one-question conversations.
    function conversations() {
        const groups = new Map();
        readHistory().forEach(item => {
            const id = item.threadId || `single-${item.at}`;
            if (!groups.has(id)) groups.set(id, []);
            groups.get(id).push(item);
        });
        return [...groups.values()]
            .map(items => items.sort((x, y) => x.at - y.at))
            .sort((x, y) => y[y.length - 1].at - x[x.length - 1].at);
    }

    function openFromHistory(turns) {
        ui.question.value = "";
        fitQuestionBox();
        ui.answer.classList.remove("is-pending");
        conversation = turns.map(entry => ({
            question: entry.asked || entry.question, shown: entry.question,
            payload: entry.payload, followUp: Boolean(entry.followUp)
        }));
        threadId = turns[0].threadId || null;
        focusIndex = conversation.length - 1;
        const newest = turns[turns.length - 1];
        renderConversation();
        renderAnswer(newest.payload);
        setAskMode("follow");
        const note = element("answerSavedNote");
        const again = document.createElement("button");
        again.type = "button";
        again.className = "answer-saved-again";
        again.textContent = "Ask again";
        again.addEventListener("click", () => {
            ui.question.value = newest.question;
            fitQuestionBox();
            setAskMode("new");
            ui.form.requestSubmit();
        });
        note.replaceChildren(`Saved conversation from ${askedOn(newest.at)}. `, again, " for the latest data.");
        note.hidden = false;
        revealOpenTurn();
    }

    function removeFromHistory(turns) {
        const gone = new Set(turns.map(item => item.at));
        writeHistory(readHistory().filter(entry => !gone.has(entry.at)));
        renderHistory();
    }

    function renderHistory() {
        const box = element("answerHistory");
        const list = element("answerHistoryList");
        const more = element("answerHistoryMore");
        const all = conversations();
        list.replaceChildren();
        box.hidden = all.length === 0;
        if (!all.length) return;
        const shown = historyExpanded ? all : all.slice(0, HISTORY_SHOWN);
        shown.forEach(turns => {
            const first = turns[0];
            const row = document.createElement("li");
            const open = document.createElement("button");
            open.type = "button";
            open.className = "answer-history-open";
            const text = document.createElement("span");
            text.className = "answer-history-question";
            text.textContent = first.asked || first.question;
            const when = document.createElement("span");
            when.className = "answer-history-date";
            const count = turns.length > 1 ? `${turns.length} questions · ` : "";
            when.textContent = count + askedOn(turns[turns.length - 1].at);
            open.append(text, when);
            open.addEventListener("click", () => openFromHistory(turns));
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "answer-history-remove";
            remove.setAttribute("aria-label", `Remove the conversation "${first.question}" from your history`);
            remove.textContent = "×";
            remove.addEventListener("click", () => removeFromHistory(turns));
            row.append(open, remove);
            list.appendChild(row);
        });
        more.hidden = all.length <= HISTORY_SHOWN;
        more.textContent = historyExpanded ? "Show fewer" : `Show all ${all.length}`;
        more.setAttribute("aria-expanded", String(historyExpanded));
    }

    // The history card can be folded to its header and opened again. It
    // opens on every page load, like the map filters.
    element("answerHistoryToggle").addEventListener("click", event => {
        const open = event.currentTarget.getAttribute("aria-expanded") !== "true";
        element("answerHistoryBody").hidden = !open;
        element("answerHistory").classList.toggle("is-folded", !open);
        event.currentTarget.textContent = open ? "Hide" : "Show";
        event.currentTarget.setAttribute("aria-expanded", String(open));
    });

    element("answerHistoryMore").addEventListener("click", () => {
        historyExpanded = !historyExpanded;
        renderHistory();
    });
    element("answerHistoryClear").addEventListener("click", () => {
        if (!window.confirm("Clear your saved conversations from this browser?")) return;
        try { window.localStorage.removeItem(HISTORY_KEY); } catch (error) { /* storage unavailable */ }
        historyExpanded = false;
        renderHistory();
    });
    renderHistory();

    ui.form.addEventListener("submit", async (event) => {
        event.preventDefault();

        const question = ui.question.value.trim();
        if (!question) return;

        if (ui.askButton.disabled) return;
        ui.askButton.disabled = true;
        setAnswerLoading(true);
        showMessage("Checking the available data…");
        activeGeoids = new Set();
        updateHighlights();
        refreshLegendForSelection();
        drawAnswerRings([]);

        try {
            if (demoMode) {
                renderAnswer(demoAnswer);
            } else {
                let previewShown = false;
                const context = askMode() === "follow" ? thread.slice() : null;
                // A follow-up is added at the end of the conversation (it
                // builds on the open answer); a fresh question starts a new one.
                if (!context) {
                    conversation = [];
                    threadId = `t${Date.now().toString(36)}`;
                }
                focusIndex = -1;
                renderConversation({ question, followUp: Boolean(context) });
                revealOpenTurn();
                const payload = await askQuestion(question, (stage, preview) => {
                    // The data is back before the sentence is written: show
                    // the map, chart and tables now. The preview carries no
                    // written answer, only what code built from the rows.
                    if (preview && typeof preview === "object" && Array.isArray(preview.rows)) {
                        // A decision question's preview can carry a one-line
                        // headline written by code from the rows: show it as
                        // the first answer while the full one is written.
                        const summary = preview.headline
                            ? `${preview.headline} ${PENDING_HEADLINE}`
                            : PENDING_SUMMARY;
                        renderAnswer({ ...preview, summary, next_step: null });
                        ui.answer.classList.add("is-pending");
                        // Open the data so it is visible while waiting; the
                        // finished answer folds it away again as usual.
                        ui.details.open = true;
                        previewShown = true;
                        return;
                    }
                    if (previewShown) {
                        if (stage === "rewrite") ui.answer.textContent = ASK_STAGES.rewrite;
                        return;
                    }
                    if (ASK_STAGES[stage]) showMessage(ASK_STAGES[stage]);
                }, context);
                ui.answer.classList.remove("is-pending");
                renderAnswer(payload);
                if (isSavable(payload)) {
                    // Only a real answer moves the conversation on; after a
                    // refusal or error, the user can rephrase and still follow up.
                    conversation.push({ question, shown: (payload.asked || question).trim(),
                                        payload, followUp: Boolean(context) });
                    focusIndex = conversation.length - 1;
                    renderConversation();
                    revealOpenTurn();
                    ui.question.value = "";
                    fitQuestionBox();
                    setAskMode("follow");
                }
                saveToHistory(question, payload, thread, threadId);
            }
        } catch (error) {
            console.warn("CivicLens answer request failed:", error);
            ui.answer.classList.remove("is-pending");
            showMessage(
                `The server could not answer this question right now. ${SCOPE_MESSAGE}`,
                true
            );
        } finally {
            ui.askButton.disabled = false;
            setAnswerLoading(false);
        }
    });

    element("answerPlacesToggle").addEventListener("click", event => {
        setAnswerPlacesOpen(event.currentTarget.getAttribute("aria-expanded") !== "true");
    });
    element("answerPlacesMore").addEventListener("click", event => {
        showAnswerPlaces(event.currentTarget.getAttribute("aria-expanded") !== "true");
    });
    element("answerPlacesMap").addEventListener("click", showAllAnswerPlaces);

    initBusinessLegend();
    initMap();

    loadLayers().catch((error) => {
        console.warn("CivicLens map data failed:", error);
        setBanner(
            "Could not load map data. Check the server address and try refreshing.",
            "warning"
        );
        ui.layerStatus.textContent =
            "Map layers unavailable; questions may still work.";
    });
}

initAppPage();
