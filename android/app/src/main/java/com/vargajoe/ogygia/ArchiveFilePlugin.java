package com.vargajoe.ogygia;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.provider.DocumentsContract;

import androidx.activity.result.ActivityResult;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import javax.net.ssl.HttpsURLConnection;

/** Streams solely into the document explicitly selected by the user. */
@CapacitorPlugin(name = "ArchiveFile")
public class ArchiveFilePlugin extends Plugin {
    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private Download active;

    private static final class Download {
        final PluginCall call;
        final URI url;
        final long maximum;
        String authorization;
        volatile boolean cancelled;
        volatile HttpsURLConnection connection;
        Uri destination;
        boolean settled;
        boolean pickerPending = true;
        Download(PluginCall call, URI url, long maximum, String authorization) {
            this.call = call; this.url = url; this.maximum = maximum; this.authorization = authorization;
        }
    }

    @PluginMethod
    public synchronized void saveArchiveDownload(PluginCall call) {
        if (active != null) { call.reject("An archive save is already open.", "archive_busy"); return; }
        try {
            Long maximum = call.getLong("max_bytes");
            URI url = ArchiveDownloadPolicy.validate(call.getString("server_url"), call.getString("url"), maximum == null ? 0 : maximum);
            JSObject headers = call.getObject("headers", new JSObject());
            String authorization = headers.optString("Authorization", "");
            if (!authorization.startsWith("Bearer ") || authorization.length() < 8 || authorization.length() > 8192
                    || authorization.contains("\r") || authorization.contains("\n") || headers.length() != 1) {
                throw new IllegalArgumentException();
            }
            String filename = call.getString("filename", "ogygia-archive.zip");
            if (filename.length() > 200 || filename.isEmpty() || filename.matches(".*[\\\\/\\p{Cntrl}].*")) {
                throw new IllegalArgumentException();
            }
            active = new Download(call, url, maximum, authorization);
            // Capacitor normally persists activity-call options across process
            // death. Credentials remain only in this in-memory operation.
            call.getData().remove("headers");
            Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            intent.setType("application/octet-stream");
            intent.putExtra(Intent.EXTRA_TITLE, filename);
            startActivityForResult(call, intent, "archiveDestination");
        } catch (Exception exception) {
            active = null;
            call.reject("Archive save request is invalid or the document picker is unavailable.", "archive_invalid");
        }
    }

    @ActivityCallback
    private synchronized void archiveDestination(PluginCall call, ActivityResult result) {
        Download download = active;
        if (download == null || download.call != call) return;
        download.pickerPending = false;
        if (download.cancelled) { active = null; return; }
        if (result.getResultCode() != Activity.RESULT_OK || result.getData() == null || result.getData().getData() == null) {
            finish(download, "cancelled", 0, null); return;
        }
        download.destination = result.getData().getData();
        if (!"content".equals(download.destination.getScheme())) {
            finish(download, "cancelled", 0, "archive_invalid_destination"); return;
        }
        executor.execute(() -> stream(download));
    }

    private void stream(Download download) {
        String error = null;
        long bytes = 0;
        boolean saved = false;
        try {
            if (download.cancelled) throw new java.util.concurrent.CancellationException();
            HttpsURLConnection connection = (HttpsURLConnection) download.url.toURL().openConnection();
            download.connection = connection;
            connection.setInstanceFollowRedirects(false);
            connection.setConnectTimeout(15000);
            connection.setReadTimeout(30000);
            connection.setUseCaches(false);
            connection.setRequestProperty("Authorization", download.authorization);
            connection.setRequestProperty("Accept-Encoding", "identity");
            download.authorization = null;
            if (download.cancelled) throw new java.util.concurrent.CancellationException();
            int status = connection.getResponseCode();
            if (status != 200) { error = "http_" + status; throw new java.io.IOException(); }
            long length = connection.getContentLengthLong();
            if (length > download.maximum) throw new java.io.IOException();
            try (InputStream input = connection.getInputStream();
                 OutputStream output = getContext().getContentResolver().openOutputStream(download.destination, "wt")) {
                if (output == null) throw new java.io.IOException();
                bytes = ArchiveDownloadPolicy.copy(input, output, download.maximum, () -> download.cancelled);
                if (length >= 0 && bytes != length) throw new java.io.IOException();
            }
            synchronized (this) { saved = !download.cancelled; }
        } catch (Exception exception) {
            if (!download.cancelled && error == null) error = "archive_download_failed";
        } finally {
            if (download.connection != null) download.connection.disconnect();
            download.connection = null;
            download.authorization = null;
            if (!saved && download.destination != null) {
                try {
                    if (!DocumentsContract.deleteDocument(getContext().getContentResolver(), download.destination)) {
                        error = "archive_partial_document";
                    }
                }
                catch (Exception ignored) { error = "archive_partial_document"; }
            }
            finish(download, saved ? "saved" : "cancelled", saved ? bytes : 0,
                download.cancelled && !"archive_partial_document".equals(error) ? null : error);
        }
    }

    private synchronized void finish(Download download, String status, long bytes, String error) {
        if (download.settled) return;
        download.settled = true;
        // Keep a cancelled picker tombstone until its own callback arrives.
        // Otherwise a late old picker could bind its URI to a new download.
        if (active == download && !download.pickerPending) active = null;
        download.authorization = null;
        if (error == null) download.call.resolve(new JSObject().put("status", status).put("bytes", bytes));
        else download.call.reject(error.equals("archive_partial_document")
            ? "Archive save failed. Remove the incomplete document from the chosen location."
            : "Archive download failed. Check the connection and current sign-in, then retry.", error);
    }

    @PluginMethod
    public synchronized void cancelArchiveDownloads(PluginCall call) {
        cancelActive();
        call.resolve(new JSObject().put("status", "cancelled"));
    }

    private synchronized void cancelActive() {
        Download download = active;
        if (download == null) return;
        download.cancelled = true;
        download.authorization = null;
        if (download.connection != null) download.connection.disconnect();
        if (download.destination == null) finish(download, "cancelled", 0, null);
    }

    @Override
    protected Bundle saveInstanceState() { return null; }

    @Override
    protected void handleOnDestroy() {
        cancelActive();
        executor.shutdownNow();
        super.handleOnDestroy();
    }
}
