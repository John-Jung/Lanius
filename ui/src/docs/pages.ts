/** In-app documentation.
 *
 * Kept as data rather than markup so the Docs tab stays a renderer, and
 * out of the translation catalogue because these are paragraphs, not UI
 * labels: mixing them in would make the catalogue unreadable and every
 * edit a two-locale chore.
 */

import type { Locale } from '../i18n';

export interface DocBlock {
  kind: 'text' | 'code' | 'note';
  body: string;
}

export interface DocSection {
  heading: string;
  blocks: DocBlock[];
}

export interface DocPage {
  id: string;
  title: string;
  summary: string;
  sections: DocSection[];
  /** The wiki page with the full text, also published on the website. */
  web?: string;
}

const en: DocPage[] = [
  {
    id: 'appearance',
    title: 'Appearance',
    summary: 'Theme, and the fonts used for the interface and the editors.',
    sections: [
      {
        heading: 'Theme',
        blocks: [
          {
            kind: 'text',
            body: 'Choose Steel, Classic Dark, Light, Copper, Sage, Paper, Monokai Classic, Gruvbox Dark, Dracula, Tokyo Night, Catppuccin Mocha, or Solarized Dark. Following the system is the default: Steel is used when your system is dark, and Light when it is light.',
          },
          {
            kind: 'text',
            body: 'The light theme is a separate palette rather than an inverted dark one: the same colours at dark-theme saturation are hard to read on white, and status codes in particular have to stay distinguishable.',
          },
        ],
      },
      {
        heading: 'Fonts',
        blocks: [
          {
            kind: 'text',
            body: 'Two settings, because they do different jobs. The interface font covers labels, tabs and menus. The editor font covers the request and response editors, the history table and anything else showing raw HTTP, where a monospace font keeps columns lined up.',
          },
          {
            kind: 'text',
            body: 'Sizes are adjustable independently. A preview below the controls shows the editor font at the chosen size, so you can see the effect without opening a request.',
          },
          {
            kind: 'text',
            body: 'Each font field lists the fonts installed on this machine, each drawn in its own typeface. Type to filter the list. The editor font list puts fixed-width fonts first. A name that is not in the list can still be typed and used. Clear the field to go back to the default.',
          },
          {
            kind: 'note',
            body: 'Only fonts installed on this machine can be used. If a choice is not installed, Lanius says so rather than silently falling back and leaving you wondering why nothing changed.',
          },
        ],
      },
      {
        heading: 'Where it is kept',
        blocks: [
          {
            kind: 'text',
            body: 'These choices belong to this machine rather than to a project, so they are not part of an export and do not travel with a shared project file. Reset to defaults puts everything back.',
          },
        ],
      },
    ],
  },
  {
    id: 'browser',
    title: 'Browser',
    summary: 'Open a browser that is already pointed at the proxy.',
    sections: [
      {
        heading: 'Why',
        blocks: [
          {
            kind: 'text',
            body: 'Testing a site normally starts with two chores: point a browser at the proxy, and install the CA certificate so HTTPS does not warn. Both change your machine, and the proxy setting is easy to leave switched on afterwards.',
          },
          {
            kind: 'text',
            body: 'Open browser, next to the history and in Settings, lets you choose an installed browser configured for this proxy alone. Your usual browser, its history and its logins are untouched.',
          },
        ],
      },
      {
        heading: 'What it does differently',
        blocks: [
          {
            kind: 'text',
            body: 'The browser runs in a profile of its own under the Lanius data directory, so cookies and logins from your testing do not mix with your own browsing. They persist between launches, so a session you logged into is still there tomorrow.',
          },
          {
            kind: 'text',
            body: 'Requests to localhost go through the proxy too. Browsers normally bypass the proxy for loopback addresses, which is exactly where an application under test usually lives.',
          },
          {
            kind: 'note',
            body: 'Chromium browsers trust the Lanius CA by its public key hash. Firefox uses its own certificate store and needs a one-time import into the Lanius Firefox profile. See the Firefox CA certificate guide in Docs.',
          },
        ],
      },
      {
        heading: 'Requirements',
        blocks: [
          {
            kind: 'text',
            body: 'Chrome, Chromium, Edge, Brave or Firefox. Lanius opens Firefox with a separate profile and sets its HTTP and HTTPS proxy automatically.',
          },
          {
            kind: 'text',
            body: 'If none is installed, Lanius says so rather than offering a button that cannot work. Point your own browser at the proxy address shown in Settings and install the CA from http://mitm.it instead.',
          },
        ],
      },
      {
        heading: 'Clearing up',
        blocks: [
          {
            kind: 'text',
            body: 'Clear browsing data in Settings deletes the profile: cookies, logins and history of the Lanius browser only.',
          },
        ],
      },
    ],
  },
  {
    id: 'firefox-ca',
    title: 'Firefox CA certificate',
    summary: 'Trust the Lanius CA in the separate Firefox profile for HTTPS.',
    sections: [
      {
        heading: 'Import the certificate',
        blocks: [
          {
            kind: 'text',
            body: 'Open Firefox from Lanius first. In that Firefox window, visit http://mitm.it and download the Firefox CA certificate. This page must be reached through the Lanius proxy.',
          },
          {
            kind: 'text',
            body: 'In the same Firefox window, open Settings > Privacy & Security > Certificates > View Certificates. On the Authorities tab, choose Import, select the downloaded certificate, then check "Trust this CA to identify websites" and confirm.',
          },
        ],
      },
      {
        heading: 'When to repeat it',
        blocks: [
          {
            kind: 'note',
            body: 'Import into the Firefox window opened by Lanius, not your usual Firefox profile. If you clear Lanius browsing data or replace the project CA, import the current certificate again. Never turn off certificate verification to get past an HTTPS warning.',
          },
        ],
      },
    ],
  },
  {
    id: 'cookie-import',
    title: 'Cookie import',
    summary: 'Bring a logged-in session from your usual browser into the Lanius browser.',
    web: 'cookie-import',
    sections: [
      {
        heading: 'What it does',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > Browser > Import cookies copies cookies from a browser profile you already use into the Lanius browser profile, so you do not have to log in again. Everything happens on this computer, and Lanius reports counts only, never cookie values.',
          },
          {
            kind: 'text',
            body: 'Before importing, open the destination browser from Lanius once to create its profile, then quit it. Lanius does not write into a profile that is in use. On macOS, closing the windows leaves the browser running, so press Cmd+Q in it.',
          },
        ],
      },
      {
        heading: 'Direct import',
        blocks: [
          {
            kind: 'text',
            body: '1. Choose the destination browser.\n2. Choose the source profile. Chrome, Chrome Beta, Chromium and Firefox profiles are listed with their cookie counts.\n3. Click Import cookies and confirm.',
          },
          {
            kind: 'note',
            body: 'On macOS, Keychain asks whether Lanius may read the browser key; choose Allow. On Linux, the desktop keyring must be unlocked and secret-tool installed. On Windows, recent Chrome binds cookies to Chrome itself, so they are skipped as protected. Use the extension for those.',
          },
        ],
      },
      {
        heading: 'Import with the extension',
        blocks: [
          {
            kind: 'note',
            body: 'Install the extension in the browser you normally use, the one that holds the cookies. Not in the Lanius browser.',
          },
          {
            kind: 'text',
            body: '1. Click Download Lanius extension, save lanius-cookie-transfer.zip and unzip it.\n2. In your normal browser, open chrome://extensions (edge://extensions in Edge), turn on Developer mode, choose Load unpacked and select the unzipped folder.\n3. In Lanius, choose the destination browser and click Get one-time code.\n4. In your normal browser, click the Lanius Cookie Transfer icon (it may be under the puzzle-piece menu), paste the code and click Send cookies. The code works once, for 5 minutes.\n5. Remove the extension when finished.',
          },
          {
            kind: 'text',
            body: 'The extension sends cookies only to Lanius on 127.0.0.1 and contacts no other server. Lanius accepts the transfer only with the code shown in its own window.',
          },
        ],
      },
      {
        heading: 'What is imported',
        blocks: [
          {
            kind: 'text',
            body: 'Partitioned and expired cookies are skipped. Session-only cookies get an expiry 8 hours ahead so they survive closing the browser. A cookie with the same site, name and path as an existing one replaces it. Some sites keep part of a login outside cookies and may still ask you to log in.',
          },
        ],
      },
    ],
  },
  {
    id: 'mcp',
    title: 'AI agents (MCP)',
    summary: 'Let a coding agent read your captured traffic and replay requests.',
    sections: [
      {
        heading: 'What this is',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius speaks the Model Context Protocol, so an AI coding agent can work with what you have captured instead of you pasting requests into a chat window. The agent connects to the running engine and gets a set of tools.',
          },
          {
            kind: 'text',
            body: 'Settings shows the endpoint and a configuration you can copy straight into your client. The address carries the port this engine is actually on, so it stays right even after you move the listener.',
          },
        ],
      },
      {
        heading: 'What an agent can do',
        blocks: [
          {
            kind: 'text',
            body: 'Reading: list_flows and get_flow for captured traffic, list_sites and list_endpoints to see the shape of an application, get_scope for the current scope, list_intercepted for requests held at a breakpoint, and decode_value for encoded strings.',
          },
          {
            kind: 'text',
            body: 'Acting: send_request puts a new request through the proxy, replay_flow repeats a captured one with edits, and bookmark_flow marks the returned flow ID (optionally with a highlight color). add_scope_rule changes the scope, set_intercept turns interception on and off, and forward_intercepted and drop_intercepted decide what happens to a held request.',
          },
          {
            kind: 'note',
            body: 'Sensitive headers such as Authorization and Cookie are redacted unless the agent asks for them with reveal_secrets.',
          },
        ],
      },
      {
        heading: 'Connecting a client',
        blocks: [
          {
            kind: 'text',
            body: 'Settings shows one-line commands for Codex and Claude Code using the current MCP port. Run one in a terminal on this machine. For other HTTP clients, copy the configuration from Settings:',
          },
          {
            kind: 'code',
            body: '{\n  "mcpServers": {\n    "lanius": {\n      "type": "http",\n      "url": "http://127.0.0.1:12954/mcp/mcp"\n    }\n  }\n}',
          },
          {
            kind: 'text',
            body: 'A client that only speaks stdio can run the server directly against the project database, even without the desktop app open. Reading tools and bookmark_flow work there; refresh HTTP History to see marks made by a separate stdio process. Traffic and Intercept tools need the running engine:',
          },
          {
            kind: 'code',
            body: 'python -m app.mcp',
          },
        ],
      },
      {
        heading: 'Turning it off',
        blocks: [
          {
            kind: 'text',
            body: 'An agent with these tools can send traffic through your proxy, change your scope and release held requests. Untick "Allow agents to connect" in Settings and connections are refused; the rest of Lanius is unaffected.',
          },
          {
            kind: 'note',
            body: 'The endpoint listens on this machine only, like the rest of the API, so it is not reachable from the network even when the proxy itself is.',
          },
        ],
      },
    ],
  },
  {
    id: 'listener',
    title: 'Proxy listener',
    summary:
      'Run the proxy on multiple addresses and ports.',
    sections: [
      {
        heading: 'Sending through another proxy',
        blocks: [
          {
            kind: 'text',
            body: 'In Settings > Proxy > Upstream proxy, choose Use upstream proxy and enter HTTP, HTTPS, or SOCKS5 proxy URLs. Add and reorder hops to choose the route from Lanius to the destination. Your browser still connects to Lanius. The chain is saved with the project and takes effect when applied.',
          },
          {
            kind: 'note',
            body: 'Each hop can use username/password authentication. Leave a saved password field blank to keep it. Credentials are omitted from shareable JSON exports but included in complete SQLite backups. HTTPS proxy certificates are verified; SOCKS5 UDP relay is not supported.',
          },
        ],
      },
      {
        heading: 'VPN and private CA certificates',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius terminates the browser TLS connection and starts a separate connection to the destination. If a bug-bounty VPN intercepts that second connection, the browser trusts the Lanius CA while Lanius must trust the VPN CA. The two roots do not replace or conflict with each other.',
          },
          {
            kind: 'text',
            body: 'Windows Trusted Root Certification Authorities, Linux system CA trust and macOS Keychain trust are used automatically. Restart Lanius after installing a Windows or Linux root. On other systems, or for project-only trust, add the public CA in Settings > Proxy > Upstream CA certificates. Hostname and certificate validity checks stay enabled.',
          },
          {
            kind: 'text',
            body: 'A trusted CA cannot fix a hostname mismatch. For a host you are authorized to test whose certificate is known to be wrong, add the exact host in Settings > Proxy > Upstream certificate exceptions, or use Allow this host on the failed request. Only that host skips verification in this project, and project imports never add exceptions.',
          },
          {
            kind: 'text',
            body: 'For an authorized lab with many deliberately invalid certificates, the same section can disable verification for every upstream HTTPS server after a warning confirmation. This accepts unknown issuers, hostname mismatches and expired certificates, not only self-signed certificates. Project imports never change this trust choice.',
          },
        ],
      },
      {
        heading: 'Adding and choosing listeners',
        blocks: [
          {
            kind: 'text',
            body: 'Open Settings > Proxy listener to add, edit, or remove endpoints. A local browser, phone, virtual machine, and testing tool can each use a different address or port while their traffic lands in the same project history.',
          },
          {
            kind: 'text',
            body: 'The Primary listener is used by the built-in browser and setup instructions. All listeners share the CA, upstream route, TLS settings, scope, and Lockdown policy. If one saved port is taken at startup, the other listeners remain available and the failed row shows its error.',
          },
        ],
      },
      {
        heading: 'Letting other devices through',
        blocks: [
          {
            kind: 'text',
            body: 'By default the proxy accepts connections from this machine only, which is why a phone on the same network cannot use it. The bind address changes that:',
          },
          {
            kind: 'text',
            body: 'This machine only (127.0.0.1) is the default. All interfaces (0.0.0.0) is reachable on every network this machine is connected to. A specific address is reachable on that network alone.',
          },
          {
            kind: 'text',
            body: 'Then point the other device at this machine\u2019s address and the port shown. Install the CA certificate there as well, or HTTPS will fail.',
          },
          {
            kind: 'note',
            body: 'Anyone who can reach that address can send traffic through your proxy. On a network you do not control, prefer a specific address over all interfaces.',
          },
        ],
      },
      {
        heading: 'If an address is refused',
        blocks: [
          {
            kind: 'text',
            body: 'A port in use, or an address this machine does not have, is rejected and the proxy stays where it was. You do not lose a working proxy to a typo.',
          },
        ],
      },
    ],
  },
  {
    id: 'capture',
    title: 'System capture',
    summary:
      'Intercept applications that ignore proxy settings, without configuring them.',
    sections: [
      {
        heading: 'What it does',
        blocks: [
          {
            kind: 'text',
            body: 'Most tools only see traffic from clients you have pointed at the proxy. Some applications never look at the system proxy setting, so they stay invisible. System capture takes the traffic at the operating system level instead, so an application does not need to cooperate, or even know.',
          },
        ],
      },
      {
        heading: 'Turning it on',
        blocks: [
          {
            kind: 'text',
            body: 'Open Settings, find System capture, and choose what to capture:',
          },
          {
            kind: 'text',
            body: 'Off. Only clients configured to use the proxy.\nEvery application. Everything leaving this machine.\nSelected applications. Only the processes you name.',
          },
          {
            kind: 'text',
            body: 'Selected applications gives you a list. Add a rule and type part of a name, or use Pick a running app to choose from what is running and have its full path filled in.',
          },
          {
            kind: 'text',
            body: 'Each rule matches part of the executable path, so a fragment is enough:',
          },
          {
            kind: 'code',
            body: 'chrome            Google Chrome, and anything else with chrome in its path\n/Applications/    everything installed there\npid:4123          one process',
          },
          {
            kind: 'text',
            body: 'Set a rule to Exclude to leave something out, and untick one to switch it off without deleting it. Rules take effect when you press Apply.',
          },
        ],
      },
      {
        heading: 'Approving it on macOS',
        blocks: [
          {
            kind: 'text',
            body: 'The first time you switch it on, macOS installs a network extension and asks you to approve it. Until you do, nothing is captured. Lanius shows a banner while it is waiting.',
          },
          {
            kind: 'text',
            body: 'Open System Settings > General > Login Items & Extensions > Network Extensions, and enable Mitmproxy Redirector.',
          },
          {
            kind: 'note',
            body: 'On Windows the helper needs administrator rights instead. On Linux it needs sudo and a kernel of 6.8 or newer. Lanius checks these native requirements before saving the setting and shows the exact reason when capture is unavailable.',
          },
        ],
      },
      {
        heading: 'Changing it later',
        blocks: [
          {
            kind: 'text',
            body: 'The system redirector cannot be reconfigured while it is running. Switching capture on works immediately, but changing which applications are captured, or turning it off again, takes effect the next time Lanius starts. Lanius tells you when that is the case rather than pretending the change applied.',
          },
        ],
      },
      {
        heading: 'What it will not capture',
        blocks: [
          {
            kind: 'text',
            body: 'Applications that pin their certificates refuse the connection rather than being intercepted. That is what pinning is for, and no amount of redirection changes it. Capture is also outbound only; for inbound connections use reverse proxy mode.',
          },
        ],
      },
    ],
  },
  {
    id: 'tls',
    title: 'TLS fingerprint',
    summary: 'Make the handshake towards the server look like a browser.',
    sections: [
      {
        heading: 'Why it matters',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius terminates TLS and opens its own connection to the server, so the handshake the server sees belongs to the proxy, not to your client. Servers fingerprint that handshake, and a proxy-shaped one is easy to spot and block.',
          },
        ],
      },
      {
        heading: 'Choosing a profile',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > TLS fingerprint offers Chrome, Firefox and Safari, which reorder the cipher list to match those browsers, plus Force TLS 1.2 for servers that behave differently on the older version. The cipher manager only offers suites supported by the current engine and lets you search, add, remove and reorder them. Recommended suites are shown first; reveal the full list only for legacy compatibility testing.',
          },
          {
            kind: 'text',
            body: 'Use profile defaults removes the custom order. TLS 1.3 suites are shown separately because OpenSSL does not let this control select or reorder them.',
          },
        ],
      },
      {
        heading: 'How far it goes',
        blocks: [
          {
            kind: 'note',
            body: 'This shapes the cipher list and TLS version only. A full JA3 or JA4 match would also need extension ordering and GREASE, which the underlying TLS library does not expose, so a determined fingerprinter can still tell the difference.',
          },
        ],
      },
    ],
  },
  {
    id: 'decoder',
    title: 'Decoder',
    summary: 'Chain encoding and decoding steps across several payloads at once.',
    sections: [
      {
        heading: 'Tabs',
        blocks: [
          {
            kind: 'text',
            body: 'Each tab holds its own payload and its own chain, so you can keep several tokens side by side instead of losing one to look at the next. A tab is labelled by its payload until you give it a name.',
          },
        ],
      },
      {
        heading: 'Chains',
        blocks: [
          {
            kind: 'text',
            body: 'Add steps to process the input in order, each one feeding the next. A step is a codec and a direction, so base64 decode followed by gzip decode is two steps. Every step shows its own output, so you can see where a chain goes wrong.',
          },
        ],
      },
      {
        heading: 'Reading the result',
        blocks: [
          {
            kind: 'text',
            body: 'The result pane shows the final value as text, or as a hex dump when you need the bytes. Decoding often lands on binary; when it does, the pane says so rather than filling with unreadable characters.',
          },
        ],
      },
    ],
  },
  {
    id: 'project',
    title: 'Projects',
    summary: 'Your work is saved as you go, and can be exported.',
    sections: [
      {
        heading: 'What is saved',
        blocks: [
          {
            kind: 'text',
            body: 'Choose a temporary, new, or existing project at launch. Captured traffic, scope, proxy settings, and the tabs you have open in Replay and Decoder are written to that project as you work. Use Settings > Project to switch projects.',
          },
          {
            kind: 'text',
            body: 'Closing the window or quitting Lanius saves pending tab edits before stopping the engine. A progress circle stays visible while saving and cleaning up. If saving fails, the window stays open so you can retry or cancel.',
          },
        ],
      },
      {
        heading: 'Export and import',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > Project opens a Save As dialog in the desktop app for JSON exports and complete database backups. Choose the folder and filename there. Pending tab edits are saved first, and a failed export does not replace an existing backup. Export project settings creates a smaller JSON file with scope, settings, and saved workspaces but no captured HTTP history.',
          },
          {
            kind: 'note',
            body: 'Import project accepts JSON exports and Lanius SQLite backups (.sqlite, .sqlite3, .db). SQLite restores binary bodies, WebSocket messages, bookmarks, issues and saved payload lists. Import Lanius / Burp settings accepts capture-free Lanius settings or Burp settings JSON. A Burp import converts supported scope, Match & Replace, listener, HTTP and connection settings, but never credentials, certificates, TLS bypasses, extensions, macros or scheduled tasks. Drop either settings file anywhere in the window to preview and confirm it; dropping one on the startup chooser creates a named project. Pending tab writes finish before an open-project import.',
          },
        ],
      },
      {
        heading: 'Where it lives',
        blocks: [
          {
            kind: 'text',
            body: 'Named projects sit under ~/.lanius/projects/. Choose Save project… next to Temporary project to keep its captures, open tabs and settings and continue working. When you close or switch away, you can save it, discard it, or return to your work. The previous single-database workspace is listed as Previous work. Settings shows the exact database path.',
          },
        ],
      },
      {
        heading: 'Media body storage',
        blocks: [{
          kind: 'text',
          body: 'Settings > Project > Media body storage skips image, audio and video bodies at or above the configured size. The default is 5 MB (1 MB = 1,024 × 1,024 bytes); 0 allows unlimited storage. Headers and original sizes remain, and the response shows when a body was omitted. This applies to new captures immediately, without changing forwarded traffic or existing records. The setting is saved with the project.',
        }],
      },
      {
        heading: 'Freeing disk space',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > Project > Compact project shows captured targets, request counts and stored content sizes. Select targets to permanently remove their captured requests and shrink the database. Select out-of-scope can help find noise, but review the selection before confirming. Compact database only reclaims pages freed by earlier edits without deleting requests.',
          },
        ],
      },
    ],
  },
];

const ko: DocPage[] = [
  {
    id: 'appearance',
    title: '모양',
    summary: '테마와, 인터페이스 및 편집기에 쓰이는 글꼴입니다.',
    sections: [
      {
        heading: '테마',
        blocks: [
          {
            kind: 'text',
            body: '스틸, 클래식 다크, 라이트, 구리, 세이지, 페이퍼와 모노카이 클래식, 그루브박스 다크, 드라큘라, 도쿄 나이트, Catppuccin Mocha, 솔라라이즈드 다크를 고를 수 있습니다. 기본값인 시스템 따르기는 시스템이 다크일 때 스틸, 라이트일 때 라이트를 적용합니다.',
          },
          {
            kind: 'text',
            body: '라이트 테마는 다크를 뒤집은 것이 아니라 별도의 색 구성입니다. 다크 테마의 채도를 흰 배경에 그대로 쓰면 읽기 어렵고, 특히 상태 코드는 서로 구분되어야 하기 때문입니다.',
          },
        ],
      },
      {
        heading: '글꼴',
        blocks: [
          {
            kind: 'text',
            body: '역할이 달라 두 가지로 나눠 두었습니다. 인터페이스 글꼴은 라벨, 탭, 메뉴에 쓰입니다. 편집기 글꼴은 요청과 응답 편집기, 기록 표처럼 원본 HTTP를 보여주는 곳에 쓰입니다. 그런 곳은 고정폭 글꼴이라야 열이 맞습니다.',
          },
          {
            kind: 'text',
            body: '크기는 각각 따로 조절합니다. 조절하는 자리 아래에 미리보기가 있어, 요청을 열어보지 않아도 결과를 바로 확인할 수 있습니다.',
          },
          {
            kind: 'note',
            body: '이 컴퓨터에 설치된 글꼴만 쓸 수 있습니다. 설치되어 있지 않으면 조용히 대체하지 않고 그 사실을 알려줍니다. 아무것도 바뀌지 않은 이유를 궁금해하지 않도록 하기 위해서입니다.',
          },
        ],
      },
      {
        heading: '어디에 저장되나',
        blocks: [
          {
            kind: 'text',
            body: '이 설정은 프로젝트가 아니라 이 컴퓨터에 속합니다. 따라서 내보내기에 포함되지 않고, 프로젝트 파일을 주고받아도 따라가지 않습니다. 기본값으로 되돌리기로 전부 원래대로 돌릴 수 있습니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'browser',
    title: '브라우저',
    summary: '프록시가 이미 설정된 브라우저를 엽니다.',
    sections: [
      {
        heading: '왜 필요한가',
        blocks: [
          {
            kind: 'text',
            body: '사이트를 테스트하려면 보통 두 가지를 먼저 해야 합니다. 브라우저를 프록시로 지정하고, HTTPS 경고가 뜨지 않도록 CA 인증서를 설치하는 일입니다. 둘 다 컴퓨터 설정을 바꾸고, 프록시 설정은 나중에 끄는 것을 잊기 쉽습니다.',
          },
          {
            kind: 'text',
            body: '기록 옆과 설정에 있는 브라우저 열기에서 사용할 브라우저를 고르면 이 프록시로 설정해 띄웁니다. 평소 쓰는 브라우저와 기록, 로그인은 그대로 둡니다.',
          },
        ],
      },
      {
        heading: '무엇이 다른가',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius 데이터 디렉터리 아래 별도 프로필로 실행되므로, 테스트하며 생긴 쿠키와 로그인이 평소 사용 기록과 섞이지 않습니다. 종료해도 남으므로 로그인해 둔 세션은 다음에도 유지됩니다.',
          },
          {
            kind: 'text',
            body: 'localhost 요청도 프록시를 지나갑니다. 브라우저는 보통 루프백 주소에 프록시를 쓰지 않는데, 테스트 대상 애플리케이션이 있는 곳이 대개 거기입니다.',
          },
          {
            kind: 'note',
            body: 'Chromium 계열 브라우저는 Lanius CA의 공개키 해시를 신뢰합니다. Firefox는 자체 인증서 저장소를 쓰므로 Lanius 전용 Firefox 프로필에 CA를 한 번 가져와야 합니다. 문서의 Firefox CA 인증서 안내를 참고하세요.',
          },
        ],
      },
      {
        heading: '필요한 것',
        blocks: [
          {
            kind: 'text',
            body: 'Chrome, Chromium, Edge, Brave, Firefox 중 하나가 필요합니다. Lanius는 Firefox를 별도 프로필로 열고 HTTP와 HTTPS 프록시를 자동으로 설정합니다.',
          },
          {
            kind: 'text',
            body: '하나도 없으면 동작하지 않을 버튼을 보여주는 대신 그 사실을 알려줍니다. 그때는 설정에 표시된 프록시 주소를 쓰던 브라우저에 지정하고 http://mitm.it 에서 CA를 설치하세요.',
          },
        ],
      },
      {
        heading: '정리하기',
        blocks: [
          {
            kind: 'text',
            body: '설정의 브라우징 데이터 지우기는 프로필을 삭제합니다. Lanius 브라우저의 쿠키, 로그인, 기록만 지워집니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'firefox-ca',
    title: 'Firefox CA 인증서',
    summary: 'Lanius 전용 Firefox 프로필에서 HTTPS용 CA를 신뢰합니다.',
    sections: [
      {
        heading: '인증서 가져오기',
        blocks: [
          {
            kind: 'text',
            body: '먼저 Lanius에서 Firefox를 여세요. 열린 Firefox에서 http://mitm.it 에 접속해 Firefox용 CA 인증서를 다운로드하세요. 이 페이지는 Lanius 프록시를 통해 접속해야 합니다.',
          },
          {
            kind: 'text',
            body: '같은 Firefox 창에서 설정 > 개인 정보 및 보안 > 인증서 > 인증서 보기로 이동하세요. 인증 기관 탭에서 가져오기를 누르고 다운로드한 인증서를 선택한 다음, 웹 사이트를 식별하는 데 이 인증 기관을 신뢰하는 옵션을 체크하고 확인하세요.',
          },
        ],
      },
      {
        heading: '다시 설정해야 하는 경우',
        blocks: [
          {
            kind: 'note',
            body: '평소 쓰는 Firefox가 아닌 Lanius가 연 Firefox 프로필에 가져와야 합니다. Lanius 브라우징 데이터를 지우거나 프로젝트 CA를 바꿨다면 현재 인증서를 다시 가져오세요. HTTPS 경고를 피하려고 인증서 검증을 끄지는 마세요.',
          },
        ],
      },
    ],
  },
  {
    id: 'cookie-import',
    title: '쿠키 가져오기',
    summary: '평소 쓰는 브라우저의 로그인 세션을 Lanius 브라우저로 가져옵니다.',
    web: 'cookie-import',
    sections: [
      {
        heading: '무엇을 하나요',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > 브라우저 > 쿠키 가져오기는 평소 쓰는 브라우저 프로필의 쿠키를 Lanius 브라우저 프로필로 복사해서, 다시 로그인하지 않아도 되게 합니다. 모든 작업은 이 컴퓨터 안에서만 일어나며, Lanius는 쿠키 값이 아니라 개수만 보여줍니다.',
          },
          {
            kind: 'text',
            body: '가져오기 전에 대상 브라우저를 Lanius에서 한 번 열어 프로필을 만든 뒤 종료하세요. 사용 중인 프로필에는 쓰지 않습니다. macOS에서는 창을 닫아도 브라우저가 계속 실행되므로 해당 브라우저에서 ⌘Q를 누르세요.',
          },
        ],
      },
      {
        heading: '직접 가져오기',
        blocks: [
          {
            kind: 'text',
            body: '1. 대상 브라우저를 고릅니다.\n2. 원본 프로필을 고릅니다. Chrome, Chrome Beta, Chromium, Firefox 프로필이 쿠키 개수와 함께 표시됩니다.\n3. 쿠키 가져오기를 누르고 확인합니다.',
          },
          {
            kind: 'note',
            body: 'macOS에서는 키체인이 브라우저 키 접근을 물어보면 허용을 누르세요. Linux에서는 데스크톱 키링이 잠금 해제되어 있어야 하고 secret-tool이 설치되어 있어야 합니다. Windows의 최신 Chrome은 쿠키를 Chrome 자체에 묶어 두기 때문에 보호된 쿠키로 건너뜁니다. 이런 경우 확장 프로그램을 사용하세요.',
          },
        ],
      },
      {
        heading: '확장 프로그램으로 가져오기',
        blocks: [
          {
            kind: 'note',
            body: '확장 프로그램은 쿠키가 들어 있는 평소 쓰는 브라우저에 설치하세요. Lanius 브라우저에 설치하는 것이 아닙니다.',
          },
          {
            kind: 'text',
            body: '1. Lanius 확장 프로그램 받기를 눌러 lanius-cookie-transfer.zip을 저장하고 압축을 풉니다.\n2. 평소 쓰는 브라우저에서 chrome://extensions(Edge는 edge://extensions)를 열고 개발자 모드를 켠 뒤, "압축해제된 확장 프로그램을 로드합니다"로 압축을 푼 폴더를 선택합니다.\n3. Lanius에서 대상 브라우저를 고르고 일회용 코드 발급을 누릅니다.\n4. 평소 쓰는 브라우저에서 Lanius Cookie Transfer 아이콘(퍼즐 모양 메뉴 안에 있을 수 있음)을 눌러 코드를 붙여넣고 쿠키 보내기를 누릅니다. 코드는 5분 동안 한 번만 쓸 수 있습니다.\n5. 끝나면 확장 프로그램을 제거합니다.',
          },
          {
            kind: 'text',
            body: '확장 프로그램은 127.0.0.1의 Lanius로만 쿠키를 보내고 다른 서버에는 접속하지 않습니다. Lanius는 자기 창에 표시한 코드가 있을 때만 전송을 받아들입니다.',
          },
        ],
      },
      {
        heading: '가져오는 쿠키',
        blocks: [
          {
            kind: 'text',
            body: '파티션된 쿠키와 만료된 쿠키는 건너뜁니다. 세션 전용 쿠키는 브라우저를 닫아도 남도록 8시간 뒤 만료로 저장합니다. 사이트, 이름, 경로가 같은 기존 쿠키는 교체됩니다. 로그인 정보 일부를 쿠키 밖에 두는 사이트는 다시 로그인을 요구할 수 있습니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'mcp',
    title: 'AI 에이전트 (MCP)',
    summary: '코딩 에이전트가 캡처한 트래픽을 읽고 요청을 다시 보낼 수 있게 합니다.',
    sections: [
      {
        heading: '무엇인가',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius는 Model Context Protocol을 지원합니다. 요청을 채팅창에 복사해 붙여넣는 대신, AI 코딩 에이전트가 캡처한 내용을 직접 다룰 수 있습니다. 에이전트는 실행 중인 엔진에 연결해 도구 모음을 받습니다.',
          },
          {
            kind: 'text',
            body: '설정에 엔드포인트와 클라이언트에 그대로 붙여넣을 수 있는 설정이 있습니다. 주소에는 이 엔진이 실제로 쓰는 포트가 들어가므로, 리스너를 옮겨도 계속 맞습니다.',
          },
        ],
      },
      {
        heading: '에이전트가 할 수 있는 일',
        blocks: [
          {
            kind: 'text',
            body: '읽기: 캡처한 트래픽은 list_flows와 get_flow, 애플리케이션의 구조는 list_sites와 list_endpoints, 현재 스코프는 get_scope, 중단점에 멈춘 요청은 list_intercepted, 인코딩된 문자열은 decode_value로 봅니다.',
          },
          {
            kind: 'text',
            body: '실행: send_request는 새 요청을 프록시로 보내고, replay_flow는 캡처한 요청을 수정해 다시 보냅니다. 반환된 flow ID를 bookmark_flow에 전달하면 북마크와 강조 색상을 지정할 수 있습니다. add_scope_rule은 스코프를 바꾸고, set_intercept는 가로채기를 켜고 끄며, forward_intercepted와 drop_intercepted는 멈춰 둔 요청을 내보내거나 버립니다.',
          },
          {
            kind: 'note',
            body: 'Authorization, Cookie 같은 민감한 헤더는 에이전트가 reveal_secrets로 명시하지 않으면 가려집니다.',
          },
        ],
      },
      {
        heading: '클라이언트 연결',
        blocks: [
          {
            kind: 'text',
            body: '설정에는 현재 MCP 포트에 맞춘 Codex와 Claude Code 원라인 명령어가 있습니다. 이 컴퓨터의 터미널에서 실행하세요. 다른 HTTP 클라이언트에는 설정에서 구성을 복사해 사용하세요:',
          },
          {
            kind: 'code',
            body: '{\n  "mcpServers": {\n    "lanius": {\n      "type": "http",\n      "url": "http://127.0.0.1:12954/mcp/mcp"\n    }\n  }\n}',
          },
          {
            kind: 'text',
            body: 'stdio만 지원하는 클라이언트는 데스크톱 앱 없이도 프로젝트 데이터베이스를 직접 여는 서버를 실행할 수 있습니다. 읽기 도구와 bookmark_flow를 쓸 수 있고, 별도 stdio 프로세스에서 변경한 표시는 HTTP History를 새로고침하면 보입니다. 트래픽 전송과 Intercept에는 실행 중인 엔진이 필요합니다:',
          },
          {
            kind: 'code',
            body: 'python -m app.mcp',
          },
        ],
      },
      {
        heading: '끄는 방법',
        blocks: [
          {
            kind: 'text',
            body: '이 도구를 가진 에이전트는 프록시로 트래픽을 보내고, 스코프를 바꾸고, 멈춰 둔 요청을 내보낼 수 있습니다. 설정에서 "에이전트 연결 허용"을 끄면 연결이 거부되며, 나머지 기능에는 영향이 없습니다.',
          },
          {
            kind: 'note',
            body: '엔드포인트는 나머지 API와 마찬가지로 이 컴퓨터에서만 대기합니다. 프록시 자체를 네트워크에 열어도 이쪽은 외부에서 접속할 수 없습니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'listener',
    title: '프록시 리스너',
    summary: '여러 주소와 포트에서 프록시를 실행합니다.',
    sections: [
      {
        heading: '다른 프록시를 통해 보내기',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > 프록시 > 상위 프록시에서 상위 프록시 사용을 고르고 HTTP, HTTPS 또는 SOCKS5 프록시 URL을 입력하세요. 홉을 추가하고 순서를 바꿔 Lanius에서 목적지까지의 경로를 구성할 수 있습니다. 브라우저는 계속 Lanius에 연결하며, 경로는 프로젝트에 저장되고 적용 시 바로 바뀝니다.',
          },
          {
            kind: 'note',
            body: '각 홉에서 사용자 이름/비밀번호 인증을 사용할 수 있습니다. 저장된 비밀번호 입력란은 비워 두면 기존 값을 유지합니다. 인증 정보는 공유용 JSON 내보내기에서 제외되지만 전체 SQLite 백업에는 포함됩니다. HTTPS 프록시 인증서는 검증하며 SOCKS5 UDP 릴레이는 지원하지 않습니다.',
          },
        ],
      },
      {
        heading: 'VPN 및 사설 CA 인증서',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius는 브라우저와의 TLS를 종단한 뒤 목적지로 별도 연결을 만듭니다. 버그바운티 VPN이 두 번째 연결을 가로챈다면 브라우저는 Lanius CA를, Lanius는 VPN CA를 신뢰해야 합니다. 두 루트 인증서는 서로 대체되거나 충돌하지 않습니다.',
          },
          {
            kind: 'text',
            body: 'Windows의 신뢰할 수 있는 루트 인증 기관, Linux 시스템 CA 신뢰 저장소와 macOS 키체인 신뢰는 자동으로 사용합니다. Windows 또는 Linux 루트를 설치한 뒤에는 Lanius를 다시 시작하세요. 다른 OS이거나 프로젝트에만 신뢰를 추가하려면 Settings > 프록시 > 서버 연결용 CA 인증서에서 공개 CA를 등록하세요. 호스트 이름과 인증서 유효기간 검증은 계속 유지됩니다.',
          },
          {
            kind: 'text',
            body: '호스트 이름 불일치는 CA를 신뢰해도 해결되지 않습니다. 테스트 권한이 있고 인증서가 잘못된 것으로 알려진 호스트라면 Settings > 프록시 > 서버 인증서 검증 예외에 정확한 호스트를 추가하거나, 실패한 요청에서 이 호스트 허용을 누르세요. 이 프로젝트에서 해당 호스트만 검증을 건너뛰며, 프로젝트를 가져와도 예외는 추가되지 않습니다.',
          },
        ],
      },
      {
        heading: '리스너 추가 및 대표 지정',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > 프록시 리스너에서 엔드포인트를 추가·편집·삭제할 수 있습니다. 로컬 브라우저, 휴대폰, 가상 머신, 테스트 도구가 서로 다른 주소나 포트를 사용해도 트래픽은 같은 프로젝트 히스토리에 모입니다.',
          },
          {
            kind: 'text',
            body: '대표 리스너는 내장 브라우저와 설정 안내에 사용됩니다. 모든 리스너는 CA, 상위 프록시 경로, TLS 설정, 스코프와 Lockdown 정책을 공유합니다. 시작할 때 리스너 하나의 포트가 사용 중이어도 나머지는 계속 동작하며 실패한 행에 오류가 표시됩니다.',
          },
        ],
      },
      {
        heading: '다른 기기에서 접속하기',
        blocks: [
          {
            kind: 'text',
            body: '기본값은 이 컴퓨터에서만 접속을 받습니다. 같은 네트워크의 휴대폰이 쓰지 못하는 이유가 이것입니다. 바인딩 주소를 바꾸면 됩니다:',
          },
          {
            kind: 'text',
            body: '이 컴퓨터만 (127.0.0.1) 이 기본값입니다. 모든 인터페이스 (0.0.0.0) 는 연결된 모든 네트워크에서 접속할 수 있고, 특정 주소는 그 네트워크에서만 접속할 수 있습니다.',
          },
          {
            kind: 'text',
            body: '그 다음 상대 기기의 프록시를 이 컴퓨터의 주소와 표시된 포트로 지정하세요. CA 인증서도 그 기기에 설치해야 HTTPS가 동작합니다.',
          },
          {
            kind: 'note',
            body: '그 주소에 닿을 수 있는 누구나 프록시로 트래픽을 보낼 수 있습니다. 신뢰할 수 없는 네트워크에서는 모든 인터페이스보다 특정 주소를 쓰세요.',
          },
        ],
      },
      {
        heading: '주소가 거부되면',
        blocks: [
          {
            kind: 'text',
            body: '이미 쓰이는 포트나 이 컴퓨터에 없는 주소는 거부되고, 프록시는 원래 자리를 지킵니다. 오타 때문에 잘 돌던 프록시를 잃지 않습니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'capture',
    title: '시스템 캡처',
    summary: '프록시 설정을 무시하는 앱도 별도 설정 없이 가로챕니다.',
    sections: [
      {
        heading: '무엇을 하는가',
        blocks: [
          {
            kind: 'text',
            body: '보통은 프록시를 바라보도록 설정한 클라이언트의 트래픽만 볼 수 있습니다. 일부 앱은 시스템 프록시 설정을 아예 읽지 않아서 보이지 않습니다. 시스템 캡처는 운영체제 수준에서 트래픽을 가져오므로, 앱이 협조하지 않아도, 심지어 알지 못해도 캡처됩니다.',
          },
        ],
      },
      {
        heading: '켜는 방법',
        blocks: [
          { kind: 'text', body: 'Settings 탭에서 System capture를 찾아 선택하세요.' },
          {
            kind: 'text',
            body: '끄기. 프록시로 설정된 클라이언트만 봅니다.\n모든 앱. 이 기기에서 나가는 모든 트래픽을 봅니다.\n선택한 앱. 지정한 프로세스만 봅니다.',
          },
          {
            kind: 'text',
            body: '선택한 앱을 고르면 목록이 나옵니다. 규칙을 추가해 이름 일부를 입력하거나, 실행 중인 앱에서 고르기로 선택하면 전체 경로가 채워집니다.',
          },
          {
            kind: 'text',
            body: '각 규칙은 실행 파일 경로의 일부와 일치하므로 조각만 넣어도 됩니다.',
          },
          {
            kind: 'code',
            body: 'chrome            Google Chrome 등 경로에 chrome이 든 것\n/Applications/    그 아래 설치된 모든 앱\npid:4123          특정 프로세스',
          },
          {
            kind: 'text',
            body: '제외로 바꾸면 해당 항목을 빼고, 체크를 해제하면 삭제하지 않고 잠시 끕니다. 적용을 눌러야 반영됩니다.',
          },
        ],
      },
      {
        heading: 'macOS 승인',
        blocks: [
          {
            kind: 'text',
            body: '처음 켜면 macOS가 네트워크 확장을 설치하고 승인을 요구합니다. 승인 전에는 아무것도 캡처되지 않으며, 대기 중에는 Lanius가 안내 배너를 띄웁니다.',
          },
          {
            kind: 'text',
            body: '시스템 설정 > 일반 > 로그인 항목 및 확장 프로그램 > 네트워크 확장에서 Mitmproxy Redirector를 켜세요.',
          },
          {
            kind: 'note',
            body: 'Windows에서는 대신 관리자 권한이 필요하고, Linux에서는 sudo와 커널 6.8 이상이 필요합니다. Lanius는 설정을 저장하기 전에 이 조건을 확인하고, 시스템 캡처를 사용할 수 없으면 정확한 이유를 표시합니다.',
          },
        ],
      },
      {
        heading: '나중에 바꿀 때',
        blocks: [
          {
            kind: 'text',
            body: '시스템 리다이렉터는 실행 중에 다시 설정할 수 없습니다. 켜는 것은 즉시 적용되지만, 캡처 대상을 바꾸거나 다시 끄는 것은 Lanius를 재시작해야 반영됩니다. 이 경우 Lanius가 적용된 척하지 않고 재시작이 필요하다고 알려줍니다.',
          },
        ],
      },
      {
        heading: '캡처되지 않는 것',
        blocks: [
          {
            kind: 'text',
            body: '인증서 피닝을 쓰는 앱은 가로채기 대신 연결을 거부합니다. 피닝의 목적이 그것이며 리다이렉션으로는 해결할 수 없습니다. 또한 캡처는 나가는 연결만 대상으로 하므로, 들어오는 연결은 리버스 프록시 모드를 쓰세요.',
          },
        ],
      },
    ],
  },
  {
    id: 'tls',
    title: 'TLS 지문',
    summary: '서버로 가는 핸드셰이크를 브라우저처럼 보이게 합니다.',
    sections: [
      {
        heading: '왜 필요한가',
        blocks: [
          {
            kind: 'text',
            body: 'Lanius는 TLS를 종단하고 서버에 자신의 연결을 새로 엽니다. 따라서 서버가 보는 핸드셰이크는 클라이언트가 아니라 프록시의 것입니다. 서버는 이 핸드셰이크로 지문을 만들고, 프록시 모양의 지문은 쉽게 탐지되어 차단됩니다.',
          },
        ],
      },
      {
        heading: '프로필 선택',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > TLS fingerprint에서 Chrome, Firefox, Safari를 고르면 해당 브라우저에 맞게 cipher 순서가 바뀝니다. 구버전에서 다르게 동작하는 서버를 위해 TLS 1.2 강제도 있습니다. Cipher 관리 화면에는 현재 엔진이 지원하는 항목만 나오며 검색, 추가, 제거, 순서 변경을 할 수 있습니다. 기본으로 권장 cipher만 표시하고 레거시 호환성 테스트가 필요할 때 전체 목록을 펼칩니다.',
          },
          {
            kind: 'text',
            body: '프로필 기본값 사용을 누르면 사용자 지정 순서가 제거됩니다. TLS 1.3 cipher는 이 제어로 선택하거나 순서를 바꿀 수 없어 별도로 안내합니다.',
          },
        ],
      },
      {
        heading: '한계',
        blocks: [
          {
            kind: 'note',
            body: 'cipher 목록과 TLS 버전만 바꿉니다. 완전한 JA3/JA4 일치에는 확장 순서와 GREASE가 필요한데 기반 TLS 라이브러리가 이를 제공하지 않으므로, 작정한 지문 분석은 여전히 구별할 수 있습니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'decoder',
    title: '디코더',
    summary: '여러 데이터를 동시에 두고 변환을 이어 붙입니다.',
    sections: [
      {
        heading: '탭',
        blocks: [
          {
            kind: 'text',
            body: '탭마다 자기 데이터와 자기 체인을 갖습니다. 다음 것을 보려고 이전 것을 잃지 않고 여러 토큰을 나란히 둘 수 있습니다. 이름을 지정하기 전까지는 입력값이 탭 이름이 됩니다.',
          },
        ],
      },
      {
        heading: '체인',
        blocks: [
          {
            kind: 'text',
            body: '단계를 추가하면 순서대로 변환되며 각 단계의 결과가 다음 단계로 들어갑니다. 한 단계는 코덱과 방향으로 이루어지므로 base64 디코드 후 gzip 디코드는 두 단계입니다. 단계마다 결과를 보여주므로 어디서 어긋났는지 알 수 있습니다.',
          },
        ],
      },
      {
        heading: '결과 보기',
        blocks: [
          {
            kind: 'text',
            body: '결과 창은 최종 값을 텍스트로 보여주고, 바이트가 필요하면 Hex로 전환할 수 있습니다. 디코딩 결과가 바이너리인 경우가 많은데, 그럴 때는 읽을 수 없는 문자로 채우는 대신 그렇다고 알려줍니다.',
          },
        ],
      },
    ],
  },
  {
    id: 'project',
    title: '프로젝트',
    summary: '작업은 자동으로 저장되고, 내보낼 수 있습니다.',
    sections: [
      {
        heading: '무엇이 저장되는가',
        blocks: [
          {
            kind: 'text',
            body: '시작할 때 임시, 새 프로젝트, 기존 프로젝트 중 하나를 선택합니다. 캡처한 트래픽, 범위, 프록시 설정, Replay와 Decoder에 열어 둔 탭이 해당 프로젝트에 자동 저장됩니다. Settings > Project에서 다른 프로젝트를 선택할 수 있습니다.',
          },
          {
            kind: 'text',
            body: '창을 닫거나 Lanius를 종료하면 탭의 마지막 편집을 저장한 뒤 엔진을 중지합니다. 저장과 정리 중에는 원형 진행 표시가 나타납니다. 저장에 실패하면 창을 유지하므로 다시 시도하거나 취소할 수 있습니다.',
          },
        ],
      },
      {
        heading: '내보내기와 가져오기',
        blocks: [
          {
            kind: 'text',
            body: '데스크톱 앱의 Settings > Project에서 JSON 내보내기와 전체 DB 백업을 누르면 다른 이름으로 저장 창이 열립니다. 폴더와 파일 이름을 선택하세요. 탭의 마지막 편집을 먼저 저장하며, 내보내기에 실패해도 기존 백업 파일은 대체하지 않습니다. 프로젝트 설정 내보내기는 HTTP 캡처 기록을 제외하고 범위, 설정, 저장된 작업공간을 작은 JSON 파일로 만듭니다.',
          },
          {
            kind: 'note',
            body: '프로젝트 가져오기는 JSON 내보내기와 Lanius SQLite 백업(.sqlite, .sqlite3, .db)을 지원합니다. SQLite는 바이너리 본문, WebSocket 메시지, 북마크, 이슈, 저장된 페이로드 목록까지 복원합니다. Lanius / Burp 설정 가져오기는 캡처 없는 Lanius 설정 또는 Burp 설정 JSON을 받습니다. Burp에서는 지원되는 범위, Match & Replace, 리스너, HTTP 및 연결 설정만 변환하며 인증정보, 인증서, TLS 우회, 확장, 매크로, 예약 작업은 가져오지 않습니다. 설정 파일은 창 어디에나 드롭해 미리 확인할 수 있고, 시작 화면에 드롭하면 파일명으로 새 프로젝트를 만듭니다. 열린 프로젝트에 적용할 때는 진행 중인 탭 저장을 먼저 완료합니다.',
          },
        ],
      },
      {
        heading: '어디에 있는가',
        blocks: [
          {
            kind: 'text',
            body: '이름을 붙인 프로젝트는 ~/.lanius/projects/ 아래에 저장됩니다. 임시 프로젝트 옆의 프로젝트 저장…을 누르면 캡처 기록, 열린 탭, 설정을 보관하고 계속 작업할 수 있습니다. 닫거나 전환할 때는 저장하거나, 삭제하거나, 작업으로 돌아갈 수 있습니다. 이전 단일 데이터베이스는 기존 작업으로 목록에 남습니다. 정확한 DB 경로는 Settings에 표시됩니다.',
          },
        ],
      },
      {
        heading: '미디어 본문 저장',
        blocks: [{
          kind: 'text',
          body: '설정 > 프로젝트 > 미디어 본문 저장에서 이미지·오디오·비디오 본문의 저장 제한을 조절합니다. 설정한 용량 이상이면 본문을 생략하며, 기본값은 5 MB입니다(1 MB = 1,024 × 1,024 바이트). 0은 제한 없이 저장합니다. 헤더와 원래 크기는 남기고 본문 생략 안내를 표시합니다. 새 캡처부터 즉시 적용되며 실제 전달되는 트래픽과 기존 기록은 유지됩니다. 설정은 프로젝트에 저장됩니다.',
        }],
      },
      {
        heading: '디스크 공간 정리',
        blocks: [
          {
            kind: 'text',
            body: 'Settings > 프로젝트 > 프로젝트 압축에서 수집된 Target별 요청 수와 저장된 내용 크기를 확인할 수 있습니다. 불필요한 Target을 선택하면 해당 요청을 영구 삭제하고 DB 파일을 줄입니다. 범위 밖 선택을 사용하더라도 삭제 전 목록을 확인하세요. DB 파일만 압축은 요청을 지우지 않고 이전 작업에서 비워진 공간을 회수합니다.',
          },
        ],
      },
    ],
  },
];

const PAGES: Record<Locale, DocPage[]> = { en, ko };

export function docPages(locale: Locale): DocPage[] {
  return PAGES[locale] ?? PAGES.en;
}
