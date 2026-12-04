"use strict";

(function exposeComponentUpdate(global) {
  function updateConsent(component, confirmUpdate) {
    if (!component || component.licenseChanged !== true) {
      return { proceed: true, allowLicenseChange: false };
    }
    const impact = component.licenseImpact || {};
    const current = impact.current || {};
    const latest = impact.latest || {};
    const value = input => (
      typeof input === "string" && input.trim() ? input : "—"
    );
    const confirmed = typeof confirmUpdate === "function" && confirmUpdate([
      "该更新会改变上游许可证或版权声明。",
      "当前许可证：" + value(current.license || current.standaloneLicense),
      "最新许可证：" + value(latest.license || latest.standaloneLicense),
      "当前许可证文件：" + value(current.licenseFile),
      "最新许可证文件：" + value(latest.licenseFile),
      "当前 SHA-256：" + value(current.licenseSha256),
      "最新 SHA-256：" + value(latest.licenseSha256),
      "当前 NOTICE：" + value(current.noticeFile),
      "最新 NOTICE：" + value(latest.noticeFile),
      "当前 NOTICE SHA-256：" + value(current.noticeSha256),
      "最新 NOTICE SHA-256：" + value(latest.noticeSha256),
      "",
      "确认允许应用此更新吗？",
    ].join("\n"));
    if (!confirmed) {
      return {
        proceed: false,
        allowLicenseChange: false,
        message: "已取消更新；没有发送许可证变更授权。",
      };
    }
    return { proceed: true, allowLicenseChange: true };
  }

  function updatePayload(component, allowLicenseChange) {
    return {
      id: component.id,
      commit: component.latestCommit,
      version: component.latestVersion,
      allowLicenseChange: allowLicenseChange === true,
    };
  }

  async function guardedUpdate(component, options) {
    const consent = updateConsent(component, options.confirmUpdate);
    if (!consent.proceed) {
      return {
        ...consent,
        requested: false,
        requestPayload: null,
        response: null,
      };
    }
    const requestPayload = updatePayload(component, consent.allowLicenseChange);
    const response = await options.send(requestPayload);
    return {
      ...consent,
      requested: true,
      requestPayload,
      response,
    };
  }

  global.CodingHubComponentUpdate = Object.freeze({
    updateConsent,
    updatePayload,
    guardedUpdate,
  });
})(typeof globalThis === "undefined" ? window : globalThis);
