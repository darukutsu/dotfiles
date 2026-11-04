// ==UserScript==
// @name         JFrog Artifactory - Download All
// @namespace    local.jfrog.downloadall
// @version      1.0.0
// @description  Add a Download All button to JFrog native repository listings
// @match        https://for.artifactory.siemens-healthineers.com/ui/native/*
// @grant        none
// @run-at       document-idle
// ==/UserScript==

(() => {
    'use strict';

    const DELAY_MS = 1500;

    let downloadButton;
    let isDownloading = false;

    function getFiles() {
        return [...document.querySelectorAll(
            '[data-cy="download-link"]'
        )]
        .map(link => ({
            name: link.textContent.trim(),
            url: new URL(link.getAttribute('href'), location.origin).href
        }))
        .filter(file =>
            file.name &&
            file.url.startsWith(location.origin + '/artifactory/')
        );
    }

    function sleep(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    function createButton() {
        if (downloadButton) return;

        downloadButton = document.createElement('button');

        Object.assign(downloadButton.style, {
            position: 'fixed',
            right: '25px',
            bottom: '25px',
            zIndex: '999999',
            padding: '14px 22px',
            background: '#1976d2',
            color: '#fff',
            border: 'none',
            borderRadius: '8px',
            fontSize: '15px',
            fontWeight: 'bold',
            cursor: 'pointer',
            boxShadow: '0 3px 12px #0005'
        });

        downloadButton.textContent = '⬇ Download All';

        downloadButton.addEventListener('click', downloadAll);

        document.body.appendChild(downloadButton);
    }

    async function downloadAll() {
        if (isDownloading) return;

        const files = getFiles();

        if (!files.length) {
            alert('No downloadable files found.');
            return;
        }

        if (!confirm(
            `Download all ${files.length} files?\n\n` +
            files.map(f => f.name).join('\n')
        )) return;

        isDownloading = true;

        try {
            for (let i = 0; i < files.length; i++) {
                const file = files[i];

                downloadButton.textContent =
                    `Downloading ${i + 1}/${files.length}`;

                const link = document.createElement('a');
                link.href = file.url;
                link.download = file.name;
                link.style.display = 'none';

                document.body.appendChild(link);
                link.click();
                link.remove();

                await sleep(DELAY_MS);
            }

            downloadButton.textContent = '✓ Downloads initiated';

        } finally {
            isDownloading = false;

            setTimeout(() => {
                downloadButton.textContent = '⬇ Download All';
            }, 4000);
        }
    }

    function init() {
        if (!document.body) return;

        createButton();
    }

    init();

    // Support JFrog's dynamically rendered UI
    new MutationObserver(() => {
        if (!document.getElementById(downloadButton?.id)) {
            if (!downloadButton?.isConnected) {
                downloadButton = null;
                createButton();
            }
        }
    }).observe(document.body, {
        childList: true,
        subtree: true
    });

})();
