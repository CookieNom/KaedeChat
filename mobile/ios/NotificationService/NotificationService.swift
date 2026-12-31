import CryptoKit
import UserNotifications

final class NotificationService: UNNotificationServiceExtension {
  private let appGroup = "group.chat.kaede.mobile"
  private let maxRedeemAttempts = 4
  private let wakeTTLSeconds = 600
  private let wakeClockSkewSeconds = 60
  private var handler: ((UNNotificationContent) -> Void)?
  private var content: UNMutableNotificationContent?
  private var session: URLSession?
  private var activeTask: URLSessionDataTask?
  private var pendingRetry: DispatchWorkItem?
  private var finished = false
  private var deadline: Date = .distantPast

  override func didReceive(
    _ request: UNNotificationRequest,
    withContentHandler contentHandler: @escaping (UNNotificationContent) -> Void
  ) {
    handler = contentHandler
    deadline = Date().addingTimeInterval(24)
    guard let fallback = request.content.mutableCopy() as? UNMutableNotificationContent else {
      finish(request.content)
      return
    }
    content = fallback
    guard let state = relayState(), let wake = wake(from: request.content.userInfo),
          state.routeID == wake.routeID, authenticate(wake, secret: state.wakeSecret),
          let url = URL(string: "https://\(state.home)/api/v1/users/@me/push-devices/notifications/redeem-wake") else {
      finish(fallback)
      return
    }
    let config = URLSessionConfiguration.ephemeral
    config.timeoutIntervalForRequest = 7
    config.timeoutIntervalForResource = 24
    config.waitsForConnectivity = false
    let urlSession = URLSession(configuration: config)
    session = urlSession
    var call = URLRequest(url: url)
    call.httpMethod = "POST"
    call.timeoutInterval = 7
    call.setValue("application/json", forHTTPHeaderField: "Content-Type")
    call.httpBody = try? JSONSerialization.data(withJSONObject: [
      "installation_id": state.installationID,
      "version": 2,
      "route_id": wake.routeID,
      "event_token": wake.eventToken,
      "delivery_id": wake.deliveryID,
      "expires_at": wake.expiresAt,
      "wake_mac": wake.mac,
    ])
    redeem(call: call, wake: wake, state: state, fallback: fallback, attempt: 1, session: urlSession)
  }

  private func redeem(
    call: URLRequest,
    wake: Wake,
    state: RelayState,
    fallback: UNMutableNotificationContent,
    attempt: Int,
    session: URLSession
  ) {
    guard !isFinished() else { return }
    var attemptRequest = call
    attemptRequest.timeoutInterval = min(7.0, max(1.0, deadline.timeIntervalSinceNow))
    let task = session.dataTask(with: attemptRequest) { [weak self] data, response, _ in
      guard let self else { return }
      guard !self.isFinished() else { return }
      let http = response as? HTTPURLResponse
      if http?.statusCode == 204 {
        fallback.sound = nil
        fallback.badge = nil
        if #available(iOS 15.0, *) { fallback.interruptionLevel = .passive }
        self.includeRedemption(Data(), wake: wake, state: state, content: fallback)
        self.finish(fallback)
        return
      }
      if self.shouldRetry(statusCode: http?.statusCode, attempt: attempt) {
        let delay = self.retryDelay(response: http, attempt: attempt)
        if self.deadline.timeIntervalSinceNow - delay >= 1.0 {
          let work = DispatchWorkItem { [weak self] in
            guard let self, !self.isFinished() else { return }
            self.redeem(
              call: call,
              wake: wake,
              state: state,
              fallback: fallback,
              attempt: attempt + 1,
              session: session
            )
          }
          self.completionLock.lock()
          if self.finished {
            self.completionLock.unlock()
            return
          }
          self.pendingRetry = work
          self.completionLock.unlock()
          DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + delay, execute: work)
          return
        }
      }
      guard let http,
            self.relayState()?.routeID == state.routeID,
            http.statusCode == 200, let data,
            let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
            let title = result["title"] as? String,
            let body = result["body"] as? String else {
        self.finish(fallback)
        return
      }
      self.includeRedemption(data, wake: wake, state: state, content: fallback)
      // Keep the same account-scoped identifiers as locally posted alerts.
      if let account = state.accountKey, !account.isEmpty, let kind = result["kind"] as? String {
        var cleanup = ["account_key": account]
        switch kind {
        case "direct_message", "mention", "guild_message":
          cleanup["channel_ref"] = result["channel_ref"] as? String
          cleanup["message_ref"] = result["message_ref"] as? String
        case "relationship":
          cleanup["event_ref"] = result["event_ref"] as? String
        case "call":
          cleanup["call_ref"] = result["event_ref"] as? String
        default: break
        }
        if cleanup.count > 1, let encoded = try? JSONSerialization.data(withJSONObject: cleanup) {
          fallback.userInfo["kaede_cleanup"] = String(data: encoded, encoding: .utf8)
        }
      }
      fallback.title = title
      fallback.body = body
      fallback.categoryIdentifier = self.category(for: result["kind"] as? String)
      if result["kind"] as? String == "relationship" {
        fallback.userInfo["screen"] = "friends"
      }
      if let channel = result["channel_ref"] as? String {
        fallback.threadIdentifier = channel
        fallback.userInfo["channel_ref"] = channel
      }
      if let message = result["message_ref"] as? String {
        fallback.userInfo["message_ref"] = message
      }
      self.finish(fallback)
    }
    completionLock.lock()
    if finished {
      completionLock.unlock()
      return
    }
    activeTask = task
    completionLock.unlock()
    task.resume()
  }

  private func shouldRetry(statusCode: Int?, attempt: Int) -> Bool {
    guard attempt < maxRedeemAttempts else { return false }
    guard let statusCode else { return true }
    return statusCode == 429 || statusCode >= 500
  }

  private func retryDelay(response: HTTPURLResponse?, attempt: Int) -> TimeInterval {
    if response?.statusCode == 429,
       let raw = response?.value(forHTTPHeaderField: "Retry-After"),
       let seconds = TimeInterval(raw.trimmingCharacters(in: .whitespaces)) {
      return min(3.0, max(0.25, seconds))
    }
    switch attempt {
    case 1: return 0.5
    case 2: return 1.5
    default: return 3.5
    }
  }

  private func isFinished() -> Bool {
    completionLock.lock()
    let value = finished
    completionLock.unlock()
    return value
  }

  private func includeRedemption(_ data: Data, wake: Wake, state: RelayState, content: UNMutableNotificationContent) {
    guard let key = Data(base64URLEncoded: state.wakeSecret) else { return }
    let encoded = data.base64EncodedString()
    let canonical = Data("kaede-nse-v1\n\(wake.mac)\n\(encoded)".utf8)
    content.userInfo["kaede_nse_payload"] = encoded
    content.userInfo["kaede_nse_signature"] = Data(HMAC<SHA256>.authenticationCode(for: canonical, using: SymmetricKey(data: key))).base64EncodedString()
  }

  private let completionLock = NSLock()
  private func finish(_ value: UNNotificationContent) {
    completionLock.lock()
    finished = true
    let complete = handler
    handler = nil
    let task = activeTask
    activeTask = nil
    let retry = pendingRetry
    pendingRetry = nil
    let urlSession = session
    session = nil
    completionLock.unlock()
    retry?.cancel()
    task?.cancel()
    urlSession?.invalidateAndCancel()
    complete?(value)
  }

  override func serviceExtensionTimeWillExpire() {
    if let content { finish(content) }
  }

  private func category(for kind: String?) -> String {
    switch kind {
    case "direct_message": return "kaede_dms"
    case "mention": return "kaede_mentions"
    case "guild_message": return "kaede_guilds"
    case "call": return "kaede_calls"
    case "moderation": return "kaede_moderation"
    case "relationship": return "kaede_relationships"
    default: return "kaede_activity"
    }
  }

  private func relayState() -> RelayState? {
    guard let directory = FileManager.default.containerURL(
      forSecurityApplicationGroupIdentifier: appGroup
    ), let data = try? Data(contentsOf: directory.appendingPathComponent("push-state.json")),
      let value = try? JSONDecoder().decode(RelayState.self, from: data) else { return nil }
    return value
  }

  private func wake(from info: [AnyHashable: Any]) -> Wake? {
    let now = Int(Date().timeIntervalSince1970)
    guard String(describing: info["sync_version"] ?? "") == "2",
          let routeID = info["route_id"] as? String,
          let eventToken = info["event_token"] as? String,
          let deliveryID = info["delivery_id"] as? String,
          let expiresAt = Int(String(describing: info["expires_at"] ?? "")),
          let mac = info["wake_mac"] as? String,
          expiresAt >= now,
          expiresAt <= now + wakeTTLSeconds + wakeClockSkewSeconds else { return nil }
    return Wake(routeID: routeID, eventToken: eventToken, deliveryID: deliveryID, expiresAt: expiresAt, mac: mac)
  }

  private func authenticate(_ wake: Wake, secret: String) -> Bool {
    guard let key = Data(base64URLEncoded: secret), let supplied = Data(base64URLEncoded: wake.mac) else { return false }
    let canonical = Data("2\n\(wake.routeID)\n\(wake.eventToken)\n\(wake.deliveryID)\n\(wake.expiresAt)".utf8)
    let calculated = Data(HMAC<SHA256>.authenticationCode(for: canonical, using: SymmetricKey(data: key)))
    return calculated.count == supplied.count && zip(calculated, supplied).reduce(0) { $0 | ($1.0 ^ $1.1) } == 0
  }
}

private struct RelayState: Decodable {
  let accountKey: String?
  let home: String
  let installationID: String
  let routeID: String
  let wakeSecret: String

  enum CodingKeys: String, CodingKey {
    case accountKey = "account_key"
    case home
    case installationID = "installation_id"
    case routeID = "route_id"
    case wakeSecret = "wake_secret"
  }
}

private struct Wake {
  let routeID: String
  let eventToken: String
  let deliveryID: String
  let expiresAt: Int
  let mac: String
}

private extension Data {
  init?(base64URLEncoded value: String) {
    var encoded = value.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
    encoded.append(String(repeating: "=", count: (4 - encoded.count % 4) % 4))
    self.init(base64Encoded: encoded)
  }
}
