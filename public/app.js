const els = {
  market: document.getElementById('market'),
  symbol: document.getElementById('symbol'),
  peers: document.getElementById('peers'),
  analyzeBtn: document.getElementById('analyzeBtn'),
  status: document.getElementById('status'),
  currentPrice: document.getElementById('currentPrice'),
  priceMeta: document.getElementById('priceMeta'),
  distanceHigh: document.getElementById('distanceHigh'),
  high52Meta: document.getElementById('high52Meta'),
  revAccel: document.getElementById('revAccel'),
  revAccelMeta: document.getElementById('revAccelMeta'),
  opInflect: document.getElementById('opInflect'),
  opInflectMeta: document.getElementById('opInflectMeta'),
  cfoImprove: document.getElementById('cfoImprove'),
  cfoImproveMeta: document.getElementById('cfoImproveMeta'),
  backlogMetric: document.getElementById('backlogMetric'),
  backlogMeta: document.getElementById('backlogMeta'),
  shareMetric: document.getElementById('shareMetric'),
  shareMeta: document.getElementById('shareMeta'),
  verdictList: document.getElementById('verdictList'),
  notes: document.getElementById('notes'),
  companyLine: document.getElementById('companyLine'),
  seriesTableBody: document.querySelector('#seriesTable tbody'),
};

const charts = {};

function fmtNumber(v, digits = 0) {
  if (v === null || v === undefined || Number.isNaN(v)) return '-';
  return Number(v).toLocaleString('ko-KR', { maximumFractionDigits: digits, minimumFractionDigits: digits });
}

function fmtPct(v, digits = 1) {
  if (v === null || v === undefined || Number.isNaN(v)) return '-';
  const sign = v > 0 ? '+' : '';
  return `${sign}${fmtNumber(v, digits)}%`;
}

function setStatus(msg, isError = false) {
  els.status.textContent = msg;
  els.status.classList.remove('hidden');
  els.status.classList.toggle('error', isError);
}

function clearStatus() {
  els.status.classList.add('hidden');
  els.status.textContent = '';
  els.status.classList.remove('error');
}

function destroyChart(name) {
  if (charts[name]) charts[name].destroy();
}

function createLineChart(id, labels, datasets) {
  destroyChart(id);
  const ctx = document.getElementById(id).getContext('2d');
  charts[id] = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: { legend: { display: true } },
      scales: {
        y: { ticks: { callback: (v) => fmtNumber(v) } },
      },
    },
  });
}

async function runAnalysis() {
  const market = els.market.value;
  const symbol = els.symbol.value.trim();
  const peers = els.peers.value.trim();
  if (!symbol) {
    setStatus('티커를 입력해 주세요.', true);
    return;
  }

  setStatus('데이터를 불러오는 중입니다...');
  try {
    const params = new URLSearchParams({ market, symbol, peers });
    const res = await fetch(`/api/analyze?${params.toString()}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '분석 실패');
    renderAll(data);
    clearStatus();
  } catch (err) {
    console.error(err);
    setStatus(err.message || '분석 중 오류가 발생했습니다.', true);
  }
}

function renderAll(data) {
  const { company, quote, analysis, backlog, market_share } = data;
  const series = analysis.series || [];
  const revYoy = analysis.revenue_yoy || [];
  const cfoYoy = analysis.cfo_yoy || [];
  const labels = series.map(x => x.quarter);

  els.companyLine.textContent = `${company.name || '-'} · ${company.symbol || '-'} · ${company.market || '-'} · 현재가 공급자: ${quote.provider || '-'}`;

  els.currentPrice.textContent = fmtNumber(quote.current_price, 2);
  els.priceMeta.textContent = `${quote.currency || ''} · ${quote.exchange || ''}`;

  els.distanceHigh.textContent = fmtPct(quote.distance_from_52w_high_pct, 2);
  els.high52Meta.textContent = `52주 고가 ${fmtNumber(quote.high_52w, 2)} / 저가 ${fmtNumber(quote.low_52w, 2)}`;

  els.revAccel.textContent = fmtPct(analysis.revenue_acceleration_pctp, 1);
  els.revAccelMeta.textContent = `최근 YoY ${fmtPct(lastNonNull(revYoy), 1)} / 직전 YoY ${fmtPct(lastNonNull(revYoy.slice(0, -1)), 1)}`;

  els.opInflect.textContent = analysis.operating_margin_inflection?.description || '-';
  els.opInflectMeta.textContent = `최근 영업이익률 ${fmtPct(lastNonNull(series.map(x => x.operating_margin)), 1)}`;

  els.cfoImprove.textContent = fmtPct(analysis.cfo_acceleration_pctp, 1);
  els.cfoImproveMeta.textContent = `CF 마진 변화 ${fmtPct(analysis.cfo_margin_change_pctp, 1)} / 최근 CF YoY ${fmtPct(lastNonNull(cfoYoy), 1)}`;

  if (backlog.mode === 'filing_count_proxy') {
    els.backlogMetric.textContent = fmtPct(backlog.growth_pct, 1);
    els.backlogMeta.textContent = `최근 12개월 ${backlog.recent_12m_count}건 / 직전 12개월 ${backlog.prior_12m_count}건`;
  } else {
    els.backlogMetric.textContent = backlog.mode === 'unsupported_exact_auto' ? '범용 자동화 한계' : '-';
    els.backlogMeta.textContent = backlog.description || '-';
  }

  if (market_share.mode === 'peer_revenue_share_proxy') {
    els.shareMetric.textContent = `${fmtPct(market_share.latest_share_pct, 1)} / ${fmtPct(market_share.change_vs_4q_ago_pctp, 1)}p`;
    els.shareMeta.textContent = `경쟁사 ${market_share.peer_count}개 기준 매출 비중 프록시`;
  } else {
    els.shareMetric.textContent = '-';
    els.shareMeta.textContent = market_share.description || '-';
  }

  els.verdictList.innerHTML = '';
  (analysis.verdicts || []).forEach(v => {
    const li = document.createElement('li');
    li.textContent = v;
    els.verdictList.appendChild(li);
  });
  els.notes.innerHTML = [backlog.description, market_share.description, ...(data.notes || [])]
    .filter(Boolean)
    .map(x => `<div>• ${x}</div>`)
    .join('');

  els.seriesTableBody.innerHTML = '';
  series.forEach((row, idx) => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${row.quarter}</td>
      <td>${fmtNumber(row.revenue, 0)}</td>
      <td>${fmtPct(revYoy[idx], 1)}</td>
      <td>${fmtNumber(row.operating_income, 0)}</td>
      <td>${fmtPct(row.operating_margin, 1)}</td>
      <td>${fmtNumber(row.cfo, 0)}</td>
      <td>${fmtPct(cfoYoy[idx], 1)}</td>
      <td>${fmtPct(row.cfo_margin, 1)}</td>
    `;
    els.seriesTableBody.appendChild(tr);
  });

  createLineChart('priceChart', quote.history.map(x => x.date), [
    { label: '종가', data: quote.history.map(x => x.close), borderWidth: 2, tension: 0.15 },
    { label: '52주 고가', data: quote.history.map(() => quote.high_52w), borderDash: [6, 4], borderWidth: 1 },
  ]);

  createLineChart('fundChart', labels, [
    { label: '매출', data: series.map(x => x.revenue), borderWidth: 2, yAxisID: 'y' },
    { label: '영업이익률', data: series.map(x => x.operating_margin), borderWidth: 2, yAxisID: 'y1' },
    { label: '영업CF마진', data: series.map(x => x.cfo_margin), borderWidth: 2, yAxisID: 'y1' },
  ]);
  charts['fundChart'].options.scales = {
    y: { type: 'linear', position: 'left', ticks: { callback: (v) => fmtNumber(v) } },
    y1: { type: 'linear', position: 'right', grid: { drawOnChartArea: false }, ticks: { callback: (v) => `${v}%` } },
  };
  charts['fundChart'].update();

  createLineChart('growthChart', labels, [
    { label: '매출 YoY', data: revYoy, borderWidth: 2 },
    { label: '영업CF YoY', data: cfoYoy, borderWidth: 2 },
  ]);

  const sharePoints = market_share.points || [];
  createLineChart('shareChart', sharePoints.map(x => x.quarter), [
    { label: '점유율 프록시', data: sharePoints.map(x => x.share_pct), borderWidth: 2 },
  ]);
}

function lastNonNull(arr) {
  for (let i = arr.length - 1; i >= 0; i--) {
    const v = arr[i];
    if (v !== null && v !== undefined && !Number.isNaN(v)) return v;
  }
  return null;
}

document.getElementById('analyzeBtn').addEventListener('click', runAnalysis);
window.addEventListener('load', runAnalysis);
