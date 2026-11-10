// Shared helpers for the pages. No build step.
const TR = (() => {
  const cfg = JSON.parse(document.getElementById("cfg").textContent);
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const colors = () => ({
    voltage: css("--voltage"), hifi: css("--hifi"), frequency: css("--frequency"), thd: css("--thd"),
    band: css("--band"), bandEdge: css("--band-edge"), text: css("--text"), muted: css("--muted"), line: css("--line"),
  });
  const timeFmt = (opts) => new Intl.DateTimeFormat(undefined, { timeZone: cfg.tz, ...opts });
  const fmtTime = (ms, withDate = true) => timeFmt(withDate
    ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" }
    : { hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(new Date(ms));
  const fmtDay = (ms) => timeFmt({ year: "numeric", month: "short", day: "numeric" }).format(new Date(ms));
  const fmtClock = (ms) => timeFmt({ hour: "numeric", minute: "2-digit" }).format(new Date(ms));
  const fmtShortDay = (ms) => timeFmt({ month: "short", day: "numeric" }).format(new Date(ms));
  const num = (v, d = 1) => (v === null || v === undefined || Number.isNaN(v)) ? "–" : Number(v).toFixed(d);
  async function get(url) {
    const r = await fetch(url, { headers: { Accept: "application/json" } });
    if (r.status === 401) { location.href = "/login"; throw new Error("sign in"); }
    if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
    return r.json();
  }
  // Status of a voltage against ANSI Range A, as a glyph, a word and a class: never colour alone.
  function voltStatus(v) {
    if (v === null || v === undefined) return { glyph: "○", word: "No reading", cls: "idle" };
    if (v < cfg.sag_below) return { glyph: "▼", word: "Sag", cls: "bad" };
    if (v > cfg.swell_above) return { glyph: "▲", word: "Swell", cls: "bad" };
    if (v < cfg.range_a[0]) return { glyph: "▽", word: "Below Range A", cls: "warn" };
    if (v > cfg.range_a[1]) return { glyph: "△", word: "Above Range A", cls: "warn" };
    return { glyph: "✓", word: "In Range A", cls: "ok" };
  }
  const HAZARD = {
    unknown: { glyph: "○", cls: "idle" }, no_hazards: { glyph: "✓", cls: "ok" }, learning: { glyph: "◐", cls: "idle" },
    reviewed_not_fire: { glyph: "✓", cls: "ok" }, elevated_suspicious: { glyph: "▲", cls: "warn" },
    power_quality_hazard: { glyph: "▲", cls: "warn" }, fire_hazard: { glyph: "■", cls: "bad" },
  };
  // Event kinds: a glyph and a word for each, with a hue-distinct colour on top.
  const EVENT = {
    sag: { glyph: "▼", word: "Sag", color: "--hifi" },
    swell: { glyph: "▲", word: "Swell", color: "--frequency" },
    power_cut: { glyph: "■", word: "Power cut (inferred)", color: "--thd" },
    sensor_silent: { glyph: "●", word: "Sensor silent", color: "--muted" },
    not_recorded: { glyph: "◆", word: "Not recorded", color: "--muted" },
    PowerOutage: { glyph: "■", word: "Outage (Ting)", color: "--thd" },
    CommunityPowerOutage: { glyph: "■", word: "Area outage (Ting)", color: "--thd" },
    PowerRestored: { glyph: "✓", word: "Power restored (Ting)", color: "--voltage" },
    PowerOrInternetRestored: { glyph: "✓", word: "Restored (Ting)", color: "--voltage" },
    PowerOutageAndRestored: { glyph: "□", word: "Short outage (Ting)", color: "--thd" },
    Sag: { glyph: "▼", word: "Sag (Ting)", color: "--hifi" },
    Swell: { glyph: "▲", word: "Swell (Ting)", color: "--frequency" },
  };
  const eventInfo = (kind) => EVENT[kind] || { glyph: "★", word: kind, color: "--band-edge" };
  function chart(el) {
    const c = echarts.init(el, null, { renderer: "canvas" });
    new ResizeObserver(() => c.resize()).observe(el);
    return c;
  }
  // head formats the tooltip's time: fmtTime by default, fmtDay for charts with one point a day.
  function baseOption(head = fmtTime) {
    const k = colors();
    return {
      animation: false,
      textStyle: { color: k.text },
      grid: { left: 52, right: 52, top: 30, bottom: 50 },
      // Times in the recorder's time zone, not the browser's: the tooltip and the axis both format them.
      tooltip: { trigger: "axis", formatter: (ps) => {
        const list = Array.isArray(ps) ? ps : [ps];
        if (!list.length) return "";
        const top = head(list[0].value[0]);
        const rows = list.filter(p => p.value[1] !== null && p.value[1] !== undefined && p.seriesName)
          .map(p => {
            // A stacked series (History's high) carries its real value third, after the gap it stacks.
            const y = p.value.length > 2 && typeof p.value[2] === "number" ? p.value[2] : p.value[1];
            return `${p.marker} ${p.seriesName}: <b>${typeof y === "number" ? y.toFixed(y > 50 && y < 70 ? 3 : 2) : y}</b>`;
          });
        return [top, ...rows].join("<br>");
      } },
      legend: { show: false },
      // Labels show minutes at most, so ticks never come closer than a minute (or they repeat "9:58 PM").
      xAxis: { type: "time", minInterval: 60000, axisLabel: { color: k.muted, hideOverlap: true, formatter: (v) => fmtClock(v) },
               axisLine: { lineStyle: { color: k.line } } },
      dataZoom: [{ type: "inside" }, { type: "slider", height: 18, bottom: 6 }],
    };
  }
  // Range A as a shaded band, cut off where the axis ends, and its two limits as dashed lines. ECharts leaves out a
  // mark line outside the axis, so a dashed line is always a real limit, never the edge of the chart.
  function rangeBand() {
    return { silent: true, itemStyle: { color: colors().band }, data: [[{ yAxis: cfg.range_a[0] }, { yAxis: cfg.range_a[1] }]] };
  }
  function rangeEdges() {
    const k = colors();
    return cfg.range_a.map(v => ({ yAxis: v, label: { show: false }, emphasis: { disabled: true },
                                   lineStyle: { color: k.bandEdge, type: "dashed", width: 1.2 } }));
  }
  const qs = (o) => new URLSearchParams(Object.entries(o).filter(([, v]) => v !== undefined && v !== null)).toString();
  const serial = () => {
    const sel = document.getElementById("serial");
    return sel ? sel.value : (cfg.sensors[0] || {}).serial;
  };
  return { cfg, colors, fmtTime, fmtDay, fmtClock, fmtShortDay, num, get, voltStatus, HAZARD, eventInfo, chart, baseOption, rangeBand, rangeEdges, qs,
           serial, css };
})();
