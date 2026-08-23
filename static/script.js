let currentJobId = null;
let completedJobId = null;

let statusTimer = null;

let sourceType = null;
let totalVideos = 0;

let isCancelling = false;


/* =========================================
   HELPER
========================================= */

function $(id) {
    return document.getElementById(id);
}


/* =========================================
   ERROR
========================================= */

function showError(message) {
    const box = $("error");

    if (!box) {
        console.error(message);
        return;
    }

    // Works whether errorMessage exists or not
    const messageBox = $("errorMessage");

    if (messageBox) {
        messageBox.textContent = message;
    } else {
        box.textContent = message;
    }

    box.classList.remove("hidden");
}


function hideError() {
    const box = $("error");

    if (box) {
        box.classList.add("hidden");
    }
}


/* =========================================
   STOP STATUS TIMER
========================================= */

function stopStatusTimer() {
    if (statusTimer !== null) {
        clearInterval(statusTimer);
        statusTimer = null;
    }
}


/* =========================================
   RESET PROGRESS UI
========================================= */

function resetProgressUI() {
    if ($("progress")) {
        $("progress").style.width = "0%";
    }

    if ($("percent")) {
        $("percent").textContent = "0%";
    }

    if ($("count")) {
        $("count").textContent = "0 / 0 videos";
    }

    if ($("currentTitle")) {
        $("currentTitle").textContent = "Preparing...";
    }

    if ($("cancelBtn")) {
        $("cancelBtn").classList.remove("hidden");
        $("cancelBtn").disabled = false;
        $("cancelBtn").textContent = "×  Cancel download";
    }
}


/* =========================================
   LOAD VIDEO / PLAYLIST INFO
========================================= */

async function loadInfo() {
    hideError();

    const url = $("url")?.value.trim();

    if (!url) {
        showError("Paste a YouTube URL first.");
        return;
    }

    const button = $("loadBtn");

    if (!button) {
        showError("Load button not found.");
        return;
    }

    button.disabled = true;
    button.innerHTML = `<span>Loading...</span>`;

    try {
        const response = await fetch("/api/info", {
            method: "POST",

            headers: {
                "Content-Type": "application/json"
            },

            body: JSON.stringify({
                url: url
            })
        });

        const data = await response.json();

        if (!response.ok) {
            throw new Error(
                data.error || "Could not load the URL."
            );
        }

        sourceType = data.type;
        totalVideos = Number(data.total || 0);

        if ($("title")) {
            $("title").textContent =
                data.title || "YouTube";
        }

        if ($("total")) {
            $("total").textContent =
                totalVideos;
        }

        if ($("info")) {
            $("info").classList.remove("hidden");
        }

        if ($("settings")) {
            $("settings").classList.remove("hidden");
        }


        /* VIDEO */

        if (data.type === "video") {
            if ($("rangeFields")) {
                $("rangeFields").classList.add("hidden");
            }
        }


        /* PLAYLIST */

        else {
            if ($("rangeFields")) {
                $("rangeFields").classList.remove("hidden");
            }

            if ($("start")) {
                $("start").value = 1;
            }

            if ($("end")) {
                $("end").value = totalVideos;
            }
        }

    } catch (error) {
        showError(
            error.message ||
            "Could not load the URL."
        );

    } finally {
        button.disabled = false;

        button.innerHTML = `
            <span>Load</span>
            <span class="arrow">→</span>
        `;
    }
}


/* =========================================
   START DOWNLOAD
========================================= */

async function startDownload() {
    hideError();

    /*
     * Don't allow another download while
     * one is already running.
     */
    if (currentJobId) {
        showError(
            "A download is already running."
        );
        return;
    }

    const url = $("url")?.value.trim();

    if (!url) {
        showError(
            "Paste a YouTube URL first."
        );
        return;
    }

    const quality =
        $("quality")?.value || "best";

    let start = 1;
    let end = 1;


    /* =====================================
       PLAYLIST RANGE
    ===================================== */

    if (sourceType === "playlist") {
        start = parseInt(
            $("start")?.value,
            10
        );

        end = parseInt(
            $("end")?.value,
            10
        );

        if (
            !Number.isInteger(start) ||
            !Number.isInteger(end)
        ) {
            showError(
                "Enter valid start and end video numbers."
            );
            return;
        }

        if (
            start < 1 ||
            end < start ||
            end > totalVideos
        ) {
            showError(
                `Choose a valid range from 1 to ${totalVideos}.`
            );
            return;
        }
    }


    const button = $("downloadBtn");

    if (!button) {
        showError(
            "Download button not found."
        );
        return;
    }


    button.disabled = true;

    button.innerHTML = `
        <span>Starting download...</span>
    `;

    isCancelling = false;
    completedJobId = null;

    stopStatusTimer();


    /* Hide old cards */

    if ($("successCard")) {
        $("successCard")
            .classList.add("hidden");
    }

    if ($("cancelledCard")) {
        $("cancelledCard")
            .classList.add("hidden");
    }


    resetProgressUI();


    try {
        const response = await fetch(
            "/api/download",
            {
                method: "POST",

                headers: {
                    "Content-Type":
                        "application/json"
                },

                body: JSON.stringify({
                    url: url,
                    start: start,
                    end: end,
                    quality: quality
                })
            }
        );


        const data =
            await response.json();


        if (!response.ok) {
            throw new Error(
                data.error ||
                "Could not start download."
            );
        }


        if (!data.jobId) {
            throw new Error(
                "Server did not return a job ID."
            );
        }


        currentJobId =
            data.jobId;


        if ($("progressCard")) {
            $("progressCard")
                .classList.remove("hidden");
        }


        if ($("count")) {
            $("count").textContent =
                `0 / ${data.total || totalVideos} videos`;
        }


        /*
         * Poll every 2 seconds.
         *
         * 700ms is unnecessarily aggressive and
         * causes Flask terminal logs to flood.
         */
        statusTimer = setInterval(
            checkStatus,
            2000
        );


        await checkStatus();

    } catch (error) {

        showError(
            error.message ||
            "Could not start download."
        );

        currentJobId = null;

    } finally {

        button.disabled = false;

        button.innerHTML = `
            <span class="download-icon">↓</span>
            <span>Download Videos</span>
        `;
    }
}


/* =========================================
   CHECK DOWNLOAD STATUS
========================================= */

async function checkStatus() {

    if (!currentJobId) {
        return;
    }

    try {

        const jobId = currentJobId;

        const response =
            await fetch(
                `/api/status/${jobId}`,
                {
                    cache: "no-store"
                }
            );


        const data =
            await response.json();


        if (!response.ok) {
            throw new Error(
                data.error ||
                "Could not get download status."
            );
        }


        /* =====================================
           PROGRESS
        ===================================== */

        let percent =
            Number(
                data.percentage || 0
            );


        percent = Math.max(
            0,
            Math.min(
                100,
                percent
            )
        );


        percent =
            Math.round(
                percent * 10
            ) / 10;


        if ($("progress")) {
            $("progress").style.width =
                `${percent}%`;
        }


        if ($("percent")) {
            $("percent").textContent =
                `${percent}%`;
        }


        const current =
            Number(
                data.current || 0
            );


        const total =
            Number(
                data.total || totalVideos || 0
            );


        if ($("count")) {
            $("count").textContent =
                `${current} / ${total} videos`;
        }


        if ($("currentTitle")) {
            $("currentTitle").textContent =
                data.currentTitle ||
                "Preparing...";
        }


        /* =====================================
           COMPLETED
        ===================================== */

        if (data.status === "completed") {

            stopStatusTimer();


            if ($("progress")) {
                $("progress").style.width =
                    "100%";
            }


            if ($("percent")) {
                $("percent").textContent =
                    "100%";
            }


            if ($("currentTitle")) {
                $("currentTitle").textContent =
                    "All videos downloaded";
            }


            if ($("cancelBtn")) {
                $("cancelBtn")
                    .classList.add("hidden");
            }


            if ($("progressCard")) {
                $("progressCard")
                    .classList.remove("hidden");
            }


            if ($("successCard")) {
                $("successCard")
                    .classList.remove("hidden");
            }


            /*
             * IMPORTANT:
             *
             * Keep the completed job ID.
             * Otherwise Download ZIP won't work.
             */
            completedJobId = jobId;

            currentJobId = null;

            isCancelling = false;

            return;
        }


        /* =====================================
           CANCELLED
        ===================================== */

        if (data.status === "cancelled") {

            stopStatusTimer();


            if ($("progressCard")) {
                $("progressCard")
                    .classList.add("hidden");
            }


            /*
             * If cancelledCard exists,
             * show it.
             *
             * Otherwise show normal error.
             */
            if ($("cancelledCard")) {

                $("cancelledCard")
                    .classList.remove("hidden");

            } else {

                showError(
                    "Download cancelled. Downloaded files were deleted."
                );
            }


            currentJobId = null;

            isCancelling = false;

            return;
        }


        /* =====================================
           ERROR
        ===================================== */

        if (data.status === "error") {

            stopStatusTimer();


            if ($("progressCard")) {
                $("progressCard")
                    .classList.add("hidden");
            }


            showError(
                data.error ||
                "Download failed."
            );


            currentJobId = null;

            isCancelling = false;

            return;
        }

    } catch (error) {

        /*
         * Don't immediately kill the download
         * because one status request failed.
         *
         * Network requests can temporarily fail.
         */
        console.error(
            "Status check failed:",
            error
        );
    }
}


/* =========================================
   CANCEL DOWNLOAD
========================================= */

async function cancelDownload() {

    if (!currentJobId) {
        return;
    }

    if (isCancelling) {
        return;
    }


    isCancelling = true;


    const jobId =
        currentJobId;


    const button =
        $("cancelBtn");


    if (button) {
        button.disabled = true;
        button.textContent =
            "Cancelling...";
    }


    if ($("currentTitle")) {
        $("currentTitle").textContent =
            "Stopping download and deleting files...";
    }


    try {

        const response =
            await fetch(
                `/api/cancel/${jobId}`,
                {
                    method: "POST",

                    headers: {
                        "Content-Type":
                            "application/json"
                    }
                }
            );


        const data =
            await response.json();


        if (!response.ok) {
            throw new Error(
                data.error ||
                "Could not cancel download."
            );
        }


        /*
         * DO NOT immediately set currentJobId = null.
         *
         * Keep polling until Flask reports
         * "cancelled".
         *
         * This gives backend time to stop yt-dlp
         * and delete the partial files.
         */


        if ($("currentTitle")) {
            $("currentTitle").textContent =
                "Cancelling... cleaning downloaded files...";
        }


        /*
         * Check status quickly after cancel.
         */
        setTimeout(
            checkStatus,
            500
        );


    } catch (error) {

        console.error(
            "Cancel error:",
            error
        );


        isCancelling = false;


        if (button) {
            button.disabled = false;

            button.textContent =
                "×  Cancel download";
        }


        showError(
            error.message ||
            "Could not cancel download."
        );
    }
}


/* =========================================
   DOWNLOAD ZIP
========================================= */

function downloadZip() {

    if (!completedJobId) {

        showError(
            "No completed download available."
        );

        return;
    }


    /*
     * Browser starts downloading the ZIP.
     */
    window.location.href =
        `/api/download/${completedJobId}`;
}


/* =========================================
   ENTER KEY
========================================= */

document.addEventListener(
    "DOMContentLoaded",
    function () {

        const urlInput =
            $("url");


        if (!urlInput) {
            return;
        }


        urlInput.addEventListener(
            "keydown",
            function (event) {

                if (
                    event.key === "Enter"
                ) {

                    event.preventDefault();

                    loadInfo();
                }
            }
        );
    }
);