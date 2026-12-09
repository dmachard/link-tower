import { state } from './state.js';
import { renderReleases } from './releases.js';
import { renderDownloads } from './downloads.js';
import { renderStats, renderSourcesDashboard } from './sources.js';
import { renderPagination } from './pagination.js';
import { renderErrors } from './errors.js';

export const fetchData = async (view) => {
    const viewState = state[view];
    if (!viewState) return;

    try {
        const isSourceRowsMode = view === 'releases' && !viewState.query;
        const url = new URL(isSourceRowsMode ? '/api/releases/by-source' : `/api/${view}`, window.location.origin);

        if (isSourceRowsMode) {
            url.searchParams.append('limit_per_source', '25');
        } else {
            url.searchParams.append('page', viewState.page);
            url.searchParams.append('limit', viewState.limit);
            if (viewState.query) url.searchParams.append('q', viewState.query);
        }

        if (viewState.category) url.searchParams.append('category', viewState.category);
        if (view === 'releases' && viewState.resolution) url.searchParams.append('resolution', viewState.resolution);
        if (view === 'releases' && viewState.year) url.searchParams.append('year', viewState.year);
        if (view === 'releases' && viewState.network) url.searchParams.append('network', viewState.network);
        if (view === 'releases' && viewState.local) url.searchParams.append('local', viewState.local);
        if (viewState.recent && !viewState.query) url.searchParams.append('recent', 'true');
        if (viewState.hours && !viewState.query) url.searchParams.append('hours', viewState.hours);

        const res = await fetch(url);
        const data = await res.json();

        if (isSourceRowsMode) {
            viewState.rows = data.rows || [];
            viewState.items = [];
            viewState.total = data.total || 0;
            viewState.pages = 0;
        } else {
            viewState.items = data.items || [];
            if (view === 'releases') viewState.rows = [];
            viewState.total = data.total || 0;
            viewState.pages = data.pages || 0;
        }

        const countEl = document.getElementById(`count-${view}`);
        if (countEl) countEl.textContent = viewState.total;
        const mobCountEl = document.getElementById(`mobile-count-${view}`);
        if (mobCountEl) mobCountEl.textContent = viewState.total;

        if (state.currentView === view) {
            if (view === 'releases') renderReleases(viewState.items);
            else if (view === 'errors') {
                renderErrors(data.items);
                renderPagination('errors');
            }
        }
    } catch (err) {
        console.error(`Error fetching ${view}:`, err);
    }
};

const updateDownloadCounters = () => {
    const activeCount = Object.keys(state.downloads.active || {}).length;
    const diskCount = (state.downloads.items || []).filter(f => !state.downloads.active?.[f.name]).length;
    const totalDownloads = diskCount + activeCount;

    const countEl = document.getElementById('count-downloads');
    if (countEl) countEl.textContent = totalDownloads;
    const mobCountEl = document.getElementById('mobile-count-downloads');
    if (mobCountEl) mobCountEl.textContent = totalDownloads;
};

export const fetchDownloads = async () => {
    try {
        const [filesRes, activeRes] = await Promise.all([
            fetch('/api/downloads'),
            fetch('/api/active-downloads'),
        ]);

        const files = filesRes.ok ? await filesRes.json() : [];
        const active = activeRes.ok ? await activeRes.json() : {};

        state.downloads.items = Array.isArray(files) ? files : [];
        state.downloads.active = (active && !active.detail) ? active : {};
        updateDownloadCounters();

        if (state.currentView === 'downloads') {
            renderDownloads(state.downloads.items);
        }
    } catch (err) {
        console.error('Error fetching downloads:', err);
    }
};

export const fetchActiveDownloads = async () => {
    try {
        const prevKeys = Object.keys(state.downloads.active || {});
        const activeRes = await fetch('/api/active-downloads');
        if (!activeRes.ok) return;

        const active = await activeRes.json();
        const nextActive = (active && !active.detail) ? active : {};
        const nextKeys = Object.keys(nextActive);
        state.downloads.active = nextActive;

        // Only hit /api/downloads (SQL + disk scan) when an active group finished and left the active map
        const groupFinished = prevKeys.some(k => !nextActive[k]);
        if (groupFinished) {
            await fetchDownloads();
            return;
        }

        updateDownloadCounters();
        if (state.currentView === 'downloads') {
            renderDownloads(state.downloads.items);
        }
    } catch (err) {
        console.error('Error polling active downloads:', err);
    }
};

export const fetchStats = async () => {
    try {
        const res = await fetch('/api/stats');
        const stats = await res.json();
        state.stats_by_source = stats.size_by_source || {};
        renderStats(stats);
    } catch (err) {
        console.error('Error fetching stats:', err);
    }
};

export const fetchSourcesDashboard = async () => {
    try {
        const res = await fetch('/api/sources/dashboard');
        const data = await res.json();
        renderSourcesDashboard(data);
    } catch (err) {
        console.error('Error fetching sources dashboard:', err);
    }
};

export const fetchErrors = async () => {
    await fetchData('errors');
};

export const fetchSources = async (loadFilters, updateTagsUI) => {
    try {
        const res = await fetch('/api/sources');
        state.sources = await res.json();
        loadFilters('releases');
        updateTagsUI('filter-tags-releases', state.releases);
    } catch (err) {
        console.error('Failed to fetch sources:', err);
    }
};

export const fetchYears = async (loadFilters, updateTagsUI) => {
    try {
        const currentYear = new Date().getFullYear();
        state.years = [currentYear, currentYear - 1];
        loadFilters('releases');
        updateTagsUI('filter-tags-releases', state.releases);
    } catch (err) {
        console.error('Failed to fetch years:', err);
    }
};

export const fetchNetworks = async (loadFilters, updateTagsUI) => {
    try {
        state.networks = ['Netflix', 'Disney+', 'HBO', 'Apple TV', 'Amazon'];
        loadFilters('releases');
        updateTagsUI('filter-tags-releases', state.releases);
    } catch (err) {
        console.error('Failed to fetch networks:', err);
    }
};

export const fetchConfig = async () => {
    const res = await fetch('/api/config');
    const cfg = await res.json();
    state.config = cfg;
    return cfg;
};

export const startDirectScan = async (url, force = false) => {
    return fetch('/api/scan/direct', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ urls: [url], force })
    });
};

export const extractText = async (text, force = false) => {
    return fetch('/api/scan/extract', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, force })
    });
};

export const downloadUrls = async (urls) => {
    return fetch('/api/download', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ urls })
    });
};

export const deleteReleases = async (ids) => {
    return fetch('/api/releases', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids })
    });
};

export const ignoreReleases = async (ids) => {
    return fetch('/api/releases/ignore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids })
    });
};

export const updateReleaseSource = async (ids, sourceName) => {
    return fetch('/api/releases/source', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids, source_name: sourceName })
    });
};

export const checkUrls = async (urls) => {
    return fetch('/api/check-links', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ urls })
    });
};

export const rescanError = async (url) => {
    return fetch(`/api/errors/rescan?url=${encodeURIComponent(url)}`, {
        method: 'POST'
    });
};
