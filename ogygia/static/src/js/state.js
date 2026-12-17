let API = '/api';
let selectedSource = 'local';
let clientMode = 'local';
let remoteServerUrl = null;
let remoteAccessToken = null;
let clientCapabilities = null;
let capabilityRefreshPromise = null;
let capabilityTimer = null;
let automaticLoginSuppressed = false;
let automaticLoginPending = null;
let automaticLoginOffline = false;
let automaticLoginRequested = false;
let nativeClientBackground = false;
let loginInProgress = false;
let activeLoginGeneration = null;
let clientLifecycleGeneration = 0;
let signInLoadingTimer = null;
let signInLoadingOwner = 0;
const clientPlatform = window.ogygiaNative?.platform || 'web';
const isAndroidClient = clientPlatform === 'android';
const REMOTE_PROFILE_STORAGE_KEY = 'ogygiaRemoteProfileV1';
let desktopClientApi = null;
let savedRemoteProfile = null;

// State
let currentFolder = 'INBOX';
let currentOutboundView = null; // drafts/outbox use the main list, not mail-folder queries
let navigationFolders = [];
let folderLoadSeq = 0;
let labelLoadSeq = 0;
let outboundNavigationSeq = 0;
let currentLabel = null;        // active label filter (null = folder mode)
let currentEmailId = null;
let currentEmail = null;
let emails = [];
let accounts = [];
let labels = [];
let filterAccountId = null;
let offset = 0;
let pageSize = 50;
let currentPage = 0;
let totalEmails = 0;
let searchTerm = '';
let searchTimeout = null;
let searchAllFolders = false;   // cross-folder search toggle
let labelsOpen = true;          // labels accordion state
let imagesEnabled = false;      // load-images toggle per email
let emailImageBlobUrls = [];    // remote and CID object URLs owned by the current reader
let selectedIds = new Set();    // multi-select: email IDs
let selectionActive = false;    // whether bulk select mode is on

// Parsed search tokens (from:, subject:, to:, body:, all:, has:)
let parsedSearch = {};          // {from, subject, to, meta, body, hasAttachment}
let sortOrder = 'date_desc';
let emailLoadSeq = 0;
let emailLoadAbortController = null;
let emailCountAbortController = null;
let emailCountIdleHandle = null;
let emailCountTimerHandle = null;

const perfState = {
	unlockStartedAt: 0,
	firstListRendered: false,
	openEmailStartById: {},
};

// Account colours (rotate for visual distinction)
const ACCT_COLORS = ['#3b82f6','#10b981','#f59e0b','#ef4444','#8b5cf6','#ec4899','#06b6d4','#f97316'];
function acctColor(id) { return ACCT_COLORS[(id - 1) % ACCT_COLORS.length]; }
