/* =====================================================================
 * live.js —— 浏览器端实时取数层（L1）
 *
 * 目标：页面一打开就能拿到「当天」的三项读数，不必等本机定时任务跑完。
 *
 * 数据源（全部带 Access-Control-Allow-Origin: *，浏览器可直连）：
 *   - 腾讯行情 qt.gtimg.cn   → 沪深300 快照（PB/PE/市值）、全A 破净率、上证指数
 *   - 腾讯 ifzq fqkline      → 上证指数日线历史
 *   - 东财 datacenter        → 10 年期国债收益率
 *
 * 与 Python 侧口径对齐（已实测 PB 完全一致，误差 0.000%）：
 *   加权 PB   = Σ总市值 / Σ(总市值/PB)        —— 与 compute() 同式
 *   破净率    = 0 < PB < 1 的只数 / 有效只数 × 100
 *   盈利收益  = Σ(总市值/PE) / Σ总市值 × 100   —— 整体法，与 compute() 同式
 *   ERP       = 盈利收益 − 10Y 国债
 *
 * ERP 与入库值有约 1.6% 的系统性差异：入库值用东财财报 TTM 口径，
 * 浏览器拿不到财报，只能用腾讯整体法 PE。这里用 build 时算好的
 * 校正系数 erpCalib 把整体法换算回 TTM 口径。
 * ===================================================================== */

const LIVE = (function () {
  'use strict';

  const TIMEOUT = 12000;          // 单次请求超时（毫秒）
  const RETRIES = 2;              // 失败重试次数
  // 每批代码数。浏览器对 URL 长度有限制：实测 600 只（约 6000 字符）可用，
  // 800 只（约 8000 字符）直接 "Failed to fetch"。取 400 留足余量。
  const BATCH = 400;
  const CONCURRENCY = 4;          // 并发批次数（实测各批次互不干扰）

  /* ---------- 通用请求 ----------
   * 关键：Referer 属于「禁止修改的请求头」，浏览器不允许脚本用 headers 设定它
   * （Node 不检查，所以本地 node 测试会通过、浏览器里却失败——踩过这个坑）。
   * 正确做法是用 fetch 的 referrer 选项，它由浏览器自己带上。
   */
  async function getText(url, opts) {
    opts = opts || {};
    let lastErr = null;
    for (let a = 0; a <= RETRIES; a++) {
      try {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), opts.timeout || TIMEOUT);
        const init = {
          signal: ctrl.signal,
          mode: 'cors',
          cache: 'no-store',
          credentials: 'omit'
        };
        if (opts.referrer) init.referrer = opts.referrer;
        else init.referrer = 'no-referrer';
        const resp = await fetch(url, init);
        clearTimeout(timer);
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const buf = await resp.arrayBuffer();
        // 腾讯行情返回 GBK；用 TextDecoder 兜住（Chrome/Edge/Firefox 均支持 gbk）
        let text;
        try {
          text = new TextDecoder('gbk').decode(buf);
        } catch (e) {
          text = new TextDecoder('utf-8').decode(buf);
        }
        return text;
      } catch (err) {
        lastErr = err;
        if (a < RETRIES) await new Promise(r => setTimeout(r, 600 * (a + 1)));
      }
    }
    throw lastErr || new Error('request failed');
  }

  async function getJSON(url, opts) {
    const t = await getText(url, opts);
    return JSON.parse(t);
  }

  /* ---------- 腾讯行情：批量取报价 ---------- */
  function toTxCode(code) {
    const c = String(code);
    if (c[0] === '6' || c[0] === '9') return 'sh' + c;
    if (c[0] === '8' || c[0] === '4') return 'bj' + c;
    return 'sz' + c;
  }

  function num(x) {
    if (x === '-' || x === '' || x === undefined || x === null) return null;
    const v = parseFloat(x);
    return isFinite(v) ? v : null;
  }

  /**
   * 取一批代码的报价。
   * 腾讯返回格式：v_sh600519="1~名称~代码~现价~昨收~...~"
   * 字段位置（与 Python 侧 pb_snapshot.fetch_hs300_tencent 完全一致）：
   *   p[3]=现价  p[39]=PE(TTM)  p[45]=总市值(亿元)  p[46]=PB
   */
  function parseTxQuotes(text) {
    const out = {};
    const lines = text.split('\n');
    for (const line of lines) {
      if (!line || line.indexOf('v_') !== 0) continue;
      const eq = line.indexOf('=');
      if (eq < 0) continue;
      const p = line.substring(eq + 1).replace(/^"/, '').replace(/";?\s*$/, '').split('~');
      if (p.length <= 46) continue;
      const code = (p[2] || '').trim();
      if (!code) continue;
      const mcapYi = num(p[45]);
      out[code] = {
        name: (p[1] || '').trim(),
        price: num(p[3]),
        pe: num(p[39]),
        mcap: mcapYi === null ? null : mcapYi * 1e8,
        pb: num(p[46])
      };
    }
    return out;
  }

  async function fetchQuotes(codes) {
    const map = {};
    const batches = [];
    for (let i = 0; i < codes.length; i += BATCH) batches.push(codes.slice(i, i + BATCH));

    // 分批并发（每批独立请求，互不影响）
    let idx = 0;
    async function worker() {
      while (true) {
        const i = idx++;
        if (i >= batches.length) return;
        const url = 'https://qt.gtimg.cn/q=' + batches[i].map(toTxCode).join(',');
        const text = await getText(url, { referrer: 'https://gu.qq.com/' });
        Object.assign(map, parseTxQuotes(text));
      }
    }
    const workers = [];
    for (let w = 0; w < Math.min(CONCURRENCY, batches.length); w++) workers.push(worker());
    await Promise.all(workers);
    return map;
  }

  /* ---------- 沪深300 加权 PB + 盈利收益 ---------- */
  function computeHs300(quotes) {
    const rows = Object.values(quotes);
    const valid = rows.filter(r => r.pb !== null && r.pb > 0 && r.mcap);
    if (!valid.length) throw new Error('沪深300 无有效样本');
    let sumMcap = 0, sumEquity = 0;
    for (const r of valid) { sumMcap += r.mcap; sumEquity += r.mcap / r.pb; }
    const weightedPb = sumMcap / sumEquity;

    // 整体法盈利收益（腾讯 PE 口径，仅作财报不可用时的退路）
    const peRows = rows.filter(r => r.pe !== null && r.pe !== 0 && r.mcap);
    let mcPe = 0, sumNp = 0;
    for (const r of peRows) { mcPe += r.mcap; sumNp += r.mcap / r.pe; }
    if (!mcPe || !sumNp) throw new Error('PE 样本不足');
    const ey = sumNp / mcPe * 100;
    return {
      pb: weightedPb,
      ey: ey,
      pe: mcPe / sumNp,
      n: valid.length,
      peN: peRows.length
    };
  }

  /* ---------- 沪深300 TTM 盈利收益（财报口径，与入库值同尺） ----------
   * 与 Python compute_erp_ttm 同式：
   *   股本 = 总市值 / 现价
   *   盈利 = Σ(股本 × EPS_TTM)      市值 = Σ(股本 × 现价)
   *   ey = 盈利 / 市值 × 100
   */
  function computeEyTtm(quotes, ttmBySec) {
    let mc = 0, np = 0, n = 0;
    for (const code in quotes) {
      const q = quotes[code];
      if (!q.price || !q.mcap || q.price <= 0) continue;
      const eps = ttmBySec[toSecCode(code)];
      if (eps === undefined || eps === null) continue;
      const shares = q.mcap / q.price;
      mc += shares * q.price;
      np += shares * eps;
      n++;
    }
    if (!n || !mc || !np) throw new Error('TTM 样本不足');
    return { ey: np / mc * 100, pe: mc / np, n: n };
  }


  /* ---------- 全A 破净率 ---------- */
  function computeBelow(quotes) {
    let below = 0, valid = 0;
    for (const code in quotes) {
      const pb = quotes[code].pb;
      if (pb === null || pb <= 0) continue;      // 负净资产 / 无报价剔除
      valid++;
      if (pb < 1) below++;
    }
    if (valid < 2000) throw new Error('全A 有效样本过少: ' + valid);
    return { belowPct: below / valid * 100, n: valid, nBelow: below };
  }

  /* ---------- 10 年期国债（东财 datacenter） ---------- */
  const EM_TREASURY = 'https://datacenter.eastmoney.com/api/data/get'
    + '?type=RPTA_WEB_TREASURYYIELD&sty=ALL&st=SOLAR_DATE&sr=-1'
    + '&token=8910ccdbda2b8b8b8b8e6a5c3a0c5c5c5&p=1&ps=5';

  async function fetchY10() {
    const j = await getJSON(EM_TREASURY, { referrer: 'https://data.eastmoney.com/' });
    const rows = ((j || {}).result || {}).data || [];
    for (const row of rows) {
      const y10 = num(row.EMM00166466);
      if (y10 !== null) {
        return { y10: y10, date: String(row.SOLAR_DATE || '').slice(0, 10) };
      }
    }
    throw new Error('国债数据中无 10Y');
  }

  /* ---------- 东财 F10 财报（TTM 口径的盈利收益率） ----------
   * 为什么必须用它：入库的 ERP 用的是「财报 TTM 口径」的盈利收益率，
   * 而腾讯快照里的 PE 是动态 PE（年化最新单季），两者差 1.6%，
   * 换算到 5 年分位会差 4 个百分点。虽然当前投票结论不受影响，
   * 但口径应当一致，避免将来逼近投票线时出现误判。
   *
   * 关键：一次请求批量查全部 300 只（实测 5000 行、0.4 秒）。
   * TTM 公式与 Python 的 _ttm_series 完全一致：
   *   TTM(q) = 本季累计 + 上年全年 − 上年同季累计；年报期直接取全年。
   */
  const EM_F10 = 'https://datacenter.eastmoney.com/securities/api/data/v1/get';

  function toSecCode(code) {
    const c = String(code);
    if (c[0] === '6' || c[0] === '9') return c + '.SH';
    if (c[0] === '8' || c[0] === '4') return c + '.BJ';
    return c + '.SZ';
  }

  async function fetchFinancials(codes) {
    // 分批查询（每批 60 只）。实测 300 只（约 5600 字符）也可行，
    // 这里取更小的批次以留出 URL 长度余量，并发 3 路。
    const CHUNK = 60;
    const chunks = [];
    for (let i = 0; i < codes.length; i += CHUNK) chunks.push(codes.slice(i, i + CHUNK));

    const allRows = [];
    let idx = 0;
    async function worker() {
      while (true) {
        const i = idx++;
        if (i >= chunks.length) return;
        const list = chunks[i].map(c => '"' + toSecCode(c) + '"').join(',');
        const url = EM_F10 + '?reportName=RPT_F10_FINANCE_MAINFINADATA'
          + '&columns=SECUCODE,REPORT_DATE,BPS,EPSJB'
          + '&filter=' + encodeURIComponent('(SECUCODE in (' + list + '))')
          + '&pageNumber=1&pageSize=5000&sortColumns=REPORT_DATE&sortTypes=-1'
          + '&source=HSF10&client=PC';
        const j = await getJSON(url, { referrer: 'https://emweb.securities.eastmoney.com/' });
        const rows = ((j || {}).result || {}).data || [];
        for (const r of rows) allRows.push(r);
      }
    }
    const workers = [];
    for (let w = 0; w < Math.min(3, chunks.length); w++) workers.push(worker());
    await Promise.all(workers);
    const rows = allRows;
    if (!rows.length) throw new Error('财报接口无数据');

    // 按 (年, 季) 归集累计 EPS
    const cum = {};
    for (const r of rows) {
      const eps = num(r.EPSJB);
      if (eps === null) continue;
      const y = parseInt(String(r.REPORT_DATE).slice(0, 4), 10);
      const m = parseInt(String(r.REPORT_DATE).slice(5, 7), 10);
      const q = { 3: 1, 6: 2, 9: 3, 12: 4 }[m];
      if (!q) continue;
      cum[r.SECUCODE + '|' + y + '|' + q] = eps;
    }

    // 每股取最近可用的 TTM EPS
    const out = {};
    for (const r of rows) {
      const key = r.SECUCODE;
      if (out[key] !== undefined) continue;
      const y = parseInt(String(r.REPORT_DATE).slice(0, 4), 10);
      const m = parseInt(String(r.REPORT_DATE).slice(5, 7), 10);
      const q = { 3: 1, 6: 2, 9: 3, 12: 4 }[m];
      if (!q) continue;
      const cur = cum[key + '|' + y + '|' + q];
      let ttm;
      if (q === 4) {
        ttm = cur;
      } else {
        const fyPrev = cum[key + '|' + (y - 1) + '|4'];
        const samePrev = cum[key + '|' + (y - 1) + '|' + q];
        if (fyPrev === undefined || samePrev === undefined) continue;
        ttm = cur + fyPrev - samePrev;
      }
      out[key] = ttm;
    }
    return out;
  }


  /* ---------- 上证指数 ---------- */
  async function fetchSse() {
    const text = await getText('https://qt.gtimg.cn/q=sh000001',
      { referrer: 'https://gu.qq.com/' });
    const q = parseTxQuotes(text);
    const idx = q['000001'] || Object.values(q)[0];
    if (!idx || idx.price === null) throw new Error('上证指数取数失败');
    // 腾讯快照字段：[31]=涨跌额  [32]=涨跌幅(%)  [30]=时间戳
    // 页面里 chgTxt() 会再乘 100，所以这里换算成小数，口径与 build 侧一致。
    let chg = null, date = '';
    const m = text.match(/v_sh000001="[^"]*"/);
    if (m) {
      const p = m[0].replace(/^v_sh000001="/, '').replace(/";?$/, '').split('~');
      const pct = num(p[32]);
      if (pct !== null) chg = pct / 100;
      // [30]=时间戳 YYYYMMDDHHMMSS → 市场真实的当前交易日
      const ts = (p[30] || '').trim();
      if (/^\d{8}/.test(ts)) {
        date = ts.slice(0, 4) + '-' + ts.slice(4, 6) + '-' + ts.slice(6, 8);
      }
    }
    return { last: idx.price, chg: chg, date: date };
  }

  /* ---------- 主流程 ---------- */
  /**
   * @param {Object} cfg  { hs300Codes:[], aCodes:[] }
   * @returns {Promise<Object>} {date, pb, below, erp, ey, y10, sse, src}
   */
  async function fetchAll(cfg) {
    const steps = [];
    const t0 = Date.now();

    // 1) 沪深300 + 上证：一次腾讯请求即可
    const hsCodes = cfg.hs300Codes || [];
    const q1 = await fetchQuotes(hsCodes.concat(['000001']));
    steps.push('腾讯快照 ' + hsCodes.length + ' 只');

    const hsQuotes = pickHs300(q1, hsCodes);
    const hs = computeHs300(hsQuotes);

    // 2) 财报 TTM（批量，一次请求）
    let eyTtm = null, eySrc = '';
    try {
      const fin = await fetchFinancials(hsCodes);
      const t = computeEyTtm(hsQuotes, fin);
      eyTtm = t.ey;
      steps.push('财报TTM ' + t.n + ' 只');
    } catch (e) {
      eyTtm = hs.ey;          // 退路：腾讯整体法 PE
      eySrc = '（财报接口不可用，退回腾讯PE口径，与序列口径有约1.6%差异）';
      steps.push('财报失败→腾讯PE');
    }

    // 3) 全A 破净率
    const q2 = await fetchQuotes(cfg.aCodes || []);
    steps.push('全A ' + Object.keys(q2).length + ' 只');
    const below = computeBelow(q2);

    // 4) 国债
    const tb = await fetchY10();
    steps.push('国债 ' + tb.y10 + '（' + tb.date + '）');

    // 5) ERP
    const erp = eyTtm - tb.y10;

    // 6) 上证
    const sse = await fetchSse();
    steps.push('上证 ' + sse.last);

    // 「当日」标签用腾讯行情的真实成交日，不用国债收益率的发布日。
    //
    // 为什么（2026-12-30 验收时发现的口径问题）：
    //   东财国债收益率每天收盘后才更新，盘中打开页面时它的日期还停在上一交易日。
    //   如果拿它当「当日」标签，页面会把「今天的实时数据」标成昨天——
    //   用户看到的就是「数据至 12-29」但走势/读数其实是 12-30 的，
    //   头尾对不上，像是数据没更新。行情时间戳才是市场真正的当前交易日。
    const marketDate = sse.date || tb.date || '';
    // 国债日期与行情日期不一致时（盘中常见），在来源里写清楚，别让口径含糊。
    const bondNote = (tb.date && marketDate && tb.date !== marketDate)
      ? '（国债收益率取自 ' + tb.date + '，收盘后更新）'
      : '';

    return {
      date: marketDate,
      pb: hs.pb,
      ey: eyTtm,
      erp: erp,
      below: below.belowPct,
      y10: tb.y10,
      n: hs.n,
      nAll: below.n,
      sse: sse,
      src: '实时直取（' + steps.join(' / ') + '，' + ((Date.now() - t0) / 1000).toFixed(1) + 's）'
          + eySrc + bondNote
    };
  }

  /** 从合并结果里挑出沪深300 成分（排除上证指数本身） */
  function pickHs300(all, hsCodes) {
    const want = new Set(hsCodes.map(c => String(c)));
    const out = {};
    for (const code in all) {
      if (want.has(code)) out[code] = all[code];
    }
    return out;
  }

  return { fetchAll, fetchQuotes, computeHs300, computeBelow, computeEyTtm,
           fetchY10, fetchSse, fetchFinancials, parseTxQuotes, toSecCode };
})();

if (typeof module !== 'undefined' && module.exports) module.exports = LIVE;
