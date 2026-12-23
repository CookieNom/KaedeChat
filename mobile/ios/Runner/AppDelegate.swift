import Flutter
import FirebaseCore
import FirebaseMessaging
import firebase_messaging
import livekit_client
import UIKit
import ImageIO
import Photos
import UserNotifications
import CallKit
import AVFAudio
import PushKit
import CryptoKit

@main
@objc class AppDelegate: FlutterAppDelegate, FlutterImplicitEngineDelegate {
  private static let appGroup = "group.chat.kaede.mobile"
  private var voiceCuePlayer: AVAudioPlayer?
  private var voiceCueFinish: (() -> Void)?
  private var voiceCueTimeout: DispatchWorkItem?
  private var screenShareChannel: FlutterMethodChannel?
  private var systemCallChannel: FlutterMethodChannel?
  private var nativeRelayDisabled = false
  private var pushStateChannel: FlutterMethodChannel?
  private var aeadChannel: FlutterMethodChannel?
  private var voipRegistry: PKPushRegistry?
  private var debugEvents: [String] = []
  private var debugLoggingEnabled: Bool {
    UserDefaults.standard.bool(forKey: "flutter.kaede.debug-logging")
  }
  private func recordDebugEvent(_ event: String) {
    guard debugLoggingEnabled else { return }
    debugEvents.append("\(ISO8601DateFormatter().string(from: Date())) \(event)")
    if debugEvents.count > 100 { debugEvents.removeFirst() }
  }

  override func application(
    _ application: UIApplication,
    didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
  ) {
    recordDebugEvent("apns_registration_succeeded")
    super.application(application, didRegisterForRemoteNotificationsWithDeviceToken: deviceToken)
  }

  override func application(
    _ application: UIApplication,
    didFailToRegisterForRemoteNotificationsWithError error: Error
  ) {
    // Only a numeric code; localized descriptions/userInfo can contain secrets.
    recordDebugEvent("apns_registration_failed code=\((error as NSError).code)")
    super.application(application, didFailToRegisterForRemoteNotificationsWithError: error)
  }

  private var voipToken: String?
  private lazy var callProvider: CXProvider = {
    let configuration = CXProviderConfiguration(localizedName: "Kaede Chat")
    configuration.supportsVideo = true
    configuration.maximumCallsPerCallGroup = 1
    configuration.supportedHandleTypes = [.generic]
    let provider = CXProvider(configuration: configuration)
    provider.setDelegate(self, queue: .main)
    return provider
  }()
  private let callController = CXCallController()
  private var callIDs: [String: UUID] = [:]
  private var callDetails: [String: (channel: String, caller: String)] = [:]
  private var pendingCallActions: [UUID: String] = [:]
  private var answerActions: [UUID: CXAnswerCallAction] = [:]
  private var activeCalls = Set<UUID>()
  private var callAccounts: [UUID: String] = [:]
  private var callAccount: String?
  private var queuedActions: [String: (action: String, arguments: [String: String])] = [:]
  private var delivering = Set<String>()
  private var callAudioActive = false
  private var externalAudio = false

  override func application(
    _ application: UIApplication,
    didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?
  ) -> Bool {
    recordDebugEvent("app_did_finish_launching")
    // UIScene registers Flutter plugins after launch. Install the notification
    // delegate now so launch-time notification responses are not missed.
    FLTFirebaseMessagingPlugin.configureNotificationCenterDelegate()
    let registry = PKPushRegistry(queue: .main)
    registry.delegate = self
    registry.desiredPushTypes = [.voIP]
    voipRegistry = registry
    return super.application(application, didFinishLaunchingWithOptions: launchOptions)
  }

  private static let clipboardImageTypes = [
    "com.compuserve.gif", "public.heic", "public.heif", "public.avif",
    "org.webmproject.webp", "public.jpeg", "public.png", "public.image",
  ]

  private static func pasteImage(_ result: @escaping FlutterResult) {
    // Read only on explicit paste. Keep encoded images off the platform channel.
    for provider in UIPasteboard.general.itemProviders {
      guard let type = clipboardImageTypes.first(where: {
        provider.hasItemConformingToTypeIdentifier($0)
      }) else { continue }
      // The temporary representation exists only for the duration of this
      // background callback. Copy encoded files without decoding camera pixels.
      provider.loadFileRepresentation(forTypeIdentifier: type) { url, _ in
        let path = url.flatMap { Self.copyPastedImage($0) }
        DispatchQueue.main.async { result(path) }
      }
      return
    }
    result(nil)
  }

  static func copyPastedImage(_ sourceURL: URL) -> String? {
    let options = [kCGImageSourceShouldCache: false] as CFDictionary
    guard let size = try? sourceURL.resourceValues(forKeys: [.fileSizeKey]).fileSize,
          size > 0, size <= 100 * 1024 * 1024,
          let source = CGImageSourceCreateWithURL(sourceURL as CFURL, options),
          let sourceType = CGImageSourceGetType(source) else { return nil }
    let type = sourceType as String
    let isHEIF = type == "public.heic" || type == "public.heif"
    let index = isHEIF ? CGImageSourceGetPrimaryImageIndex(source) : 0
    guard let properties = CGImageSourceCopyPropertiesAtIndex(source, index, options)
            as? [CFString: Any],
          let width = properties[kCGImagePropertyPixelWidth] as? Int,
          let height = properties[kCGImagePropertyPixelHeight] as? Int,
          width > 0, height > 0, width <= 100_000_000 / height else { return nil }
    // A Photos paste can include a HEIF collection. Upload just its primary
    // still, preserving transparency when present.
    let formats = ["com.compuserve.gif": "gif", "public.png": "png", "public.jpeg": "jpg",
                   "org.webmproject.webp": "webp", "public.avif": "avif"]
    let useJPEG = isHEIF && (properties[kCGImagePropertyHasAlpha] as? Bool != true)
    let file = FileManager.default.temporaryDirectory
      .appendingPathComponent("kaede-upload-" + UUID().uuidString)
      .appendingPathExtension(formats[type] ?? (useJPEG ? "jpg" : "png"))
    do {
      if formats[type] != nil {
        try FileManager.default.copyItem(at: sourceURL, to: file)
      } else {
        // Bound decoded memory when the pasteboard only offers another format.
        let thumbnailOptions: [CFString: Any] = [
          kCGImageSourceCreateThumbnailFromImageAlways: true,
          kCGImageSourceCreateThumbnailWithTransform: true,
          kCGImageSourceThumbnailMaxPixelSize: 4096,
        ]
        guard let image = CGImageSourceCreateThumbnailAtIndex(
          source, index, thumbnailOptions as CFDictionary
        ) else { return nil }
        let still = UIImage(cgImage: image)
        guard let data = useJPEG ? still.jpegData(compressionQuality: 0.95) : still.pngData()
        else { return nil }
        try data.write(to: file, options: .atomic)
      }
      return file.path
    } catch {
      try? FileManager.default.removeItem(at: file)
      return nil
    }
  }

  func didInitializeImplicitFlutterEngine(_ engineBridge: FlutterImplicitEngineBridge) {
    recordDebugEvent("implicit_engine_initializing")
    GeneratedPluginRegistrant.register(with: engineBridge.pluginRegistry)
    recordDebugEvent("plugins_registered")
    let storage = FlutterMethodChannel(
      name: "chat.kaede.mobile/storage",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    storage.setMethodCallHandler { call, result in
      if call.method == "saveVideoToPhotos", let path = call.arguments as? String {
        let url = URL(fileURLWithPath: path)
        PHPhotoLibrary.requestAuthorization(for: .addOnly) { status in
          guard status == .authorized || status == .limited else {
            DispatchQueue.main.async {
              result(FlutterError(code: "photos_denied", message: nil, details: nil))
            }
            return
          }
          PHPhotoLibrary.shared().performChanges({
            PHAssetCreationRequest.forAsset().addResource(with: .video, fileURL: url, options: nil)
          }) { saved, _ in
            DispatchQueue.main.async {
              if saved {
                result(nil)
              } else {
                result(FlutterError(code: "photos_failed", message: nil, details: nil))
              }
            }
          }
        }
        return
      }
      guard call.method == "availableBytes" else { result(FlutterMethodNotImplemented); return }
      DispatchQueue.global(qos: .utility).async {
        let values = try? FileManager.default.attributesOfFileSystem(forPath: NSHomeDirectory())
        let bytes = values?[.systemFreeSize] as? NSNumber
        DispatchQueue.main.async { result(bytes) }
      }
    }
    let clipboard = FlutterMethodChannel(
      name: "chat.kaede.mobile/clipboard",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    clipboard.setMethodCallHandler { call, result in
      switch call.method {
      case "hasImage":
        let board = UIPasteboard.general
        result(board.hasImages || board.contains(
          pasteboardTypes: Self.clipboardImageTypes, inItemSet: nil
        ))
      case "pasteImage":
        Self.pasteImage(result)
      default:
        result(FlutterMethodNotImplemented)
      }
    }
    let cues = FlutterMethodChannel(
      name: "chat.kaede.mobile/voice_cues",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    cues.setMethodCallHandler { [weak self] call, result in
      guard let self else { result(nil); return }
      if call.method == "stop" {
        self.finishVoiceCue()
        result(nil)
        return
      }
      guard ["join", "leave"].contains(call.method) else {
        result(FlutterMethodNotImplemented)
        return
      }
      self.finishVoiceCue()
      let key = FlutterDartProject.lookupKey(forAsset: "assets/sounds/\(call.method).wav")
      guard let path = Bundle.main.path(forResource: key, ofType: nil) else {
        result(FlutterError(code: "MISSING_CUE", message: nil, details: nil))
        return
      }
      do {
        // LiveKit owns the recording session and its route. Stop and release
        // the player before resolving "leave" so AVAudioSession deactivation
        // is never blocked by a still-playing cue.
        let player = try AVAudioPlayer(contentsOf: URL(fileURLWithPath: path))
        player.delegate = self
        self.voiceCuePlayer = player
        if player.play() {
          if call.method == "leave" {
            self.voiceCueFinish = { result(nil) }
            let timeout = DispatchWorkItem { [weak self] in
              self?.finishVoiceCue()
            }
            self.voiceCueTimeout = timeout
            DispatchQueue.main.asyncAfter(
              deadline: .now() + min(player.duration + 0.2, 1.0),
              execute: timeout
            )
          } else {
            result(nil)
          }
        } else {
          self.finishVoiceCue()
          result(nil)
        }
      } catch {
        self.finishVoiceCue()
        result(FlutterError(code: "CUE_FAILED", message: nil, details: nil))
      }
    }
    let channel = FlutterMethodChannel(
      name: "chat.kaede.mobile/screen_share",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    channel.setMethodCallHandler { call, result in
      switch call.method {
      case "setCaptureProfile":
        guard let arguments = call.arguments as? [String: Any],
              let width = arguments["width"] as? Int,
              let height = arguments["height"] as? Int,
              let frameRate = arguments["frameRate"] as? Int,
              (640...3840).contains(width),
              (360...2160).contains(height),
              (5...60).contains(frameRate),
              let preferences = UserDefaults(suiteName: Self.appGroup) else {
          result(FlutterError(
            code: "INVALID_SCREEN_PROFILE",
            message: "Kaede could not prepare the iOS broadcast profile.",
            details: nil
          ))
          return
        }
        preferences.set(width, forKey: "screenShare.captureWidth")
        preferences.set(height, forKey: "screenShare.captureHeight")
        preferences.set(frameRate, forKey: "screenShare.frameRate")
        result(nil)
      case "stopBroadcast":
        CFNotificationCenterPostNotification(
          CFNotificationCenterGetDarwinNotifyCenter(),
          CFNotificationName(rawValue: "iOS_BroadcastRequestStop" as CFString),
          nil,
          nil,
          true
        )
        result(nil)
      default:
        result(FlutterMethodNotImplemented)
      }
    }
    screenShareChannel = channel

    let calls = FlutterMethodChannel(
      name: "chat.kaede.mobile/system_calls",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    calls.setMethodCallHandler { [weak self] call, result in
      guard let self else { result(nil); return }
      let arguments = call.arguments as? [String: Any] ?? [:]
      if call.method == "ready" {
        self.callAccount = arguments["accountKey"] as? String
        self.reportCallAudio()
        for id in Array(self.queuedActions.keys) { self.deliverCallAction(id) }
        result(nil)
        return
      }
      if call.method == "reset" {
        self.callAccount = nil
        self.queuedActions.removeAll()
        for id in Array(self.callIDs.keys) { self.endSystemCall(callID: id) { _ in } }
        result(nil)
        return
      }
      guard let callID = arguments["callId"] as? String, !callID.isEmpty else {
        result(FlutterError(code: "INVALID_CALL", message: "A call identifier is required.", details: nil))
        return
      }
      switch call.method {
      case "showIncoming":
        let caller = arguments["callerName"] as? String ?? "Kaede caller"
        if let channel = arguments["channelRef"] as? String { self.callDetails[callID] = (channel, caller) }
        self.reportIncoming(callID: callID, caller: caller, result: result)
        if let uuid = self.callIDs[callID] { self.callAccounts[uuid] = arguments["accountKey"] as? String }
      case "setActive":
        guard let uuid = self.callIDs[callID] else { result(nil); return }
        if let answer = self.answerActions.removeValue(forKey: uuid) {
          self.activeCalls.insert(uuid)
          self.configureCallAudioSession()
          answer.fulfill(withDateConnected: Date())
        } else if !self.activeCalls.contains(uuid) {
          self.activeCalls.insert(uuid)
          self.externalAudio = true
          self.reportCallAudio()
          self.callController.request(CXTransaction(action: CXAnswerCallAction(call: uuid))) { error in
            DispatchQueue.main.async {
              if error != nil {
                self.activeCalls.remove(uuid)
                if self.activeCalls.isEmpty && self.answerActions.isEmpty && !self.callAudioActive {
                  self.externalAudio = false
                  self.reportCallAudio()
                }
              }
            }
          }
        }
        result(nil)
      case "end":
        self.endSystemCall(callID: callID, result: result)
      default:
        result(FlutterMethodNotImplemented)
      }
    }
    systemCallChannel = calls

    let pushState = FlutterMethodChannel(
      name: "chat.kaede.mobile/push_state",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    pushState.setMethodCallHandler { call, result in
      if call.method == "deliveredNotifications" {
        UNUserNotificationCenter.current().getDeliveredNotifications { notifications in
          var payloads = [String: String]()
          for notification in notifications {
            let request = notification.request
            let info = request.content.userInfo
            payloads[request.identifier] = (info["kaede_cleanup"] ?? info["payload"]) as? String
          }
          DispatchQueue.main.async { [payloads] in result(payloads) }
        }
        return
      }
      if call.method == "removeNotifications", let ids = call.arguments as? [String] {
        UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ids)
        result(nil)
        return
      }
      // Debug controls must remain available even if app-group setup failed.
      if call.method == "debugLog" {
        guard self.debugLoggingEnabled else { result(""); return }
        let registered = UIApplication.shared.isRegisteredForRemoteNotifications
        let firebaseReady = FirebaseApp.app() != nil
        let firebaseHasToken = firebaseReady && Messaging.messaging().apnsToken != nil
        result((self.debugEvents + [
          "apns_registered=\(registered)",
          "firebase_initialized=\(firebaseReady)",
          "firebase_apns_token_present=\(firebaseHasToken)",
          "voip_token_present=\(self.voipToken != nil)",
          "voip_route_present=\(self.nativeRelayState() != nil)",
        ]).joined(separator: "\n"))
        return
      }
      if call.method == "clearDebugLog" {
        self.debugEvents.removeAll()
        result(nil)
        return
      }
      guard let directory = FileManager.default.containerURL(
        forSecurityApplicationGroupIdentifier: Self.appGroup
      ) else {
        result(FlutterError(code: "APP_GROUP_UNAVAILABLE", message: "Kaede's app group is unavailable.", details: nil))
        return
      }
      var stateURL = directory.appendingPathComponent("push-state.json")
      switch call.method {
      case "setRelayState":
        guard let values = call.arguments as? [String: String],
              let home = values["home"], !home.isEmpty,
              let installationID = values["installationId"], !installationID.isEmpty,
              let routeID = values["routeId"], !routeID.isEmpty,
              let wakeSecret = values["wakeSecret"], !wakeSecret.isEmpty else {
          result(FlutterError(code: "INVALID_PUSH_STATE", message: "The relay state is incomplete.", details: nil))
          return
        }
        do {
          var state: [String: String] = [
            "home": home,
            "account_key": values["accountKey"] ?? "",
            "installation_id": installationID,
            "route_id": routeID,
            "wake_secret": wakeSecret,
          ]
          state["voip_route_id"] = values["voipRouteId"]
          state["voip_wake_secret"] = values["voipWakeSecret"]
          let data = try JSONSerialization.data(withJSONObject: state)
          try data.write(to: stateURL, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
          var attributes = URLResourceValues()
          attributes.isExcludedFromBackup = true
          try stateURL.setResourceValues(attributes)
          self.nativeRelayDisabled = false
          result(nil)
        } catch {
          self.nativeRelayDisabled = true
          try? FileManager.default.removeItem(at: stateURL)
          result(FlutterError(code: "PUSH_STATE_WRITE_FAILED", message: error.localizedDescription, details: nil))
        }
      case "clearRelayState":
        self.nativeRelayDisabled = true
        do {
          try FileManager.default.removeItem(at: stateURL)
          result(nil)
        } catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileNoSuchFileError {
          result(nil)
        } catch {
          result(FlutterError(code: "PUSH_STATE_CLEAR_FAILED", message: error.localizedDescription, details: nil))
        }
      case "voipToken":
        result(self.voipToken)
      default:
        result(FlutterMethodNotImplemented)
      }
    }
    pushStateChannel = pushState

    let aead = FlutterMethodChannel(
      name: "chat.kaede.mobile/aead",
      binaryMessenger: engineBridge.applicationRegistrar.messenger()
    )
    aead.setMethodCallHandler { call, result in
      // AES-256-GCM for the encryption store. The 16-byte tag follows the
      // ciphertext, matching the Dart cipher this stands in for.
      guard call.method == "seal" || call.method == "open" else {
        result(FlutterMethodNotImplemented)
        return
      }
      guard let arguments = call.arguments as? [String: Any],
            let key = (arguments["key"] as? FlutterStandardTypedData)?.data,
            let nonce = (arguments["nonce"] as? FlutterStandardTypedData)?.data,
            let data = (arguments["data"] as? FlutterStandardTypedData)?.data,
            let aad = (arguments["aad"] as? FlutterStandardTypedData)?.data,
            key.count == 32,
            nonce.count == 12 else {
        result(FlutterError(code: "AEAD_INVALID", message: nil, details: nil))
        return
      }
      do {
        let symmetricKey = SymmetricKey(data: key)
        let gcmNonce = try AES.GCM.Nonce(data: nonce)
        if call.method == "seal" {
          let box = try AES.GCM.seal(
            data,
            using: symmetricKey,
            nonce: gcmNonce,
            authenticating: aad
          )
          result(FlutterStandardTypedData(bytes: box.ciphertext + box.tag))
        } else {
          guard data.count >= 16 else {
            throw CryptoKitError.incorrectParameterSize
          }
          let box = try AES.GCM.SealedBox(
            nonce: gcmNonce,
            ciphertext: data.prefix(data.count - 16),
            tag: data.suffix(16)
          )
          let opened = try AES.GCM.open(box, using: symmetricKey, authenticating: aad)
          result(FlutterStandardTypedData(bytes: opened))
        }
      } catch {
        // Includes a rejected tag; Dart re-checks with its own cipher.
        result(FlutterError(code: "AEAD_FAILED", message: nil, details: nil))
      }
    }
    aeadChannel = aead
  }

  private func reportIncoming(callID: String, caller: String, result: @escaping FlutterResult) {
    if let uuid = callIDs[callID] {
      let update = CXCallUpdate()
      update.remoteHandle = CXHandle(type: .generic, value: caller)
      update.localizedCallerName = caller
      update.hasVideo = true
      callProvider.reportCall(with: uuid, updated: update)
      result(nil)
      return
    }
    let uuid = UUID()
    callIDs[callID] = uuid
    let update = CXCallUpdate()
    update.remoteHandle = CXHandle(type: .generic, value: caller)
    update.localizedCallerName = caller
    update.hasVideo = true
    callProvider.reportNewIncomingCall(with: uuid, update: update) { error in
      DispatchQueue.main.async {
        if let error {
          self.callIDs.removeValue(forKey: callID)
          self.releaseCall(uuid, callID: callID)
          result(FlutterError(code: "CALLKIT_INCOMING_FAILED", message: error.localizedDescription, details: nil))
        } else {
          result(nil)
        }
      }
    }
  }

  private func endSystemCall(callID: String, result: @escaping FlutterResult) {
    queuedActions.removeValue(forKey: callID)
    if let uuid = callIDs.removeValue(forKey: callID) {
      callProvider.reportCall(with: uuid, endedAt: Date(), reason: .remoteEnded)
      releaseCall(uuid, callID: callID)
    }
    result(nil)
  }

  private func finishVoiceCue() {
    voiceCueTimeout?.cancel()
    voiceCueTimeout = nil
    if let player = voiceCuePlayer {
      player.delegate = nil
      player.stop()
      voiceCuePlayer = nil
    }
    let completion = voiceCueFinish
    voiceCueFinish = nil
    completion?()
  }

  private func releaseCall(_ uuid: UUID, callID: String) {
    answerActions.removeValue(forKey: uuid)?.fail()
    pendingCallActions.removeValue(forKey: uuid)
    callDetails.removeValue(forKey: callID)
    callAccounts.removeValue(forKey: uuid)
    activeCalls.remove(uuid)
    if activeCalls.isEmpty && answerActions.isEmpty && !callAudioActive {
      externalAudio = false
      reportCallAudio()
    }
  }

  private func configureCallAudioSession() {
    let session = AVAudioSession.sharedInstance()
    do {
      try session.setCategory(
        .playAndRecord,
        mode: .voiceChat,
        options: [.mixWithOthers, .allowBluetooth, .allowBluetoothA2DP, .allowAirPlay]
      )
    } catch {
      recordDebugEvent("callkit_audio_session_failed code=\((error as NSError).code)")
    }
  }

  private func reportCallAudio() {
    let available = !externalAudio || callAudioActive
    if !available || systemCallChannel == nil {
      // Gate the engine off synchronously before Flutter or WebRTC can start it,
      // and sync availability directly during killed-state wakes without a channel.
      LiveKitPlugin.setEngineAvailability(isInputAvailable: available, isOutputAvailable: available)
    }
    systemCallChannel?.invokeMethod("audio", arguments: ["external": externalAudio, "active": callAudioActive])
  }
}

extension AppDelegate: PKPushRegistryDelegate {
  func pushRegistry(
    _ registry: PKPushRegistry,
    didUpdate pushCredentials: PKPushCredentials,
    for type: PKPushType
  ) {
    guard type == .voIP else { return }
    recordDebugEvent("voip_token_received")
    let token = pushCredentials.token.map { String(format: "%02x", $0) }.joined()
    let changed = voipToken != token
    voipToken = token
    if changed { pushStateChannel?.invokeMethod("voipTokenChanged", arguments: nil) }
  }

  func pushRegistry(
    _ registry: PKPushRegistry,
    didInvalidatePushTokenFor type: PKPushType
  ) {
    guard type == .voIP else { return }
    voipToken = nil
    pushStateChannel?.invokeMethod("voipTokenChanged", arguments: nil)
  }

  func pushRegistry(
    _ registry: PKPushRegistry,
    didReceiveIncomingPushWith payload: PKPushPayload,
    for type: PKPushType,
    completion: @escaping () -> Void
  ) {
    recordDebugEvent("voip_push_received")
    guard type == .voIP else { completion(); return }
    guard let wake = VoipWake(payload.dictionaryPayload),
          let state = nativeRelayState(),
          wake.routeID == state.voipRouteID,
          authenticate(wake: wake, secret: state.voipWakeSecret) else {
      recordDebugEvent("voip_wake_rejected")
      let uuid = UUID()
      let update = CXCallUpdate()
      update.remoteHandle = CXHandle(type: .generic, value: "Kaede")
      callProvider.reportNewIncomingCall(with: uuid, update: update) { error in
        if error == nil {
          self.callProvider.reportCall(with: uuid, endedAt: Date(), reason: .failed)
        }
        completion()
      }
      return
    }
    let uuid = UUID()
    callIDs[wake.deliveryID] = uuid
    callAccounts[uuid] = state.accountKey
    let update = CXCallUpdate()
    update.remoteHandle = CXHandle(type: .generic, value: "Kaede caller")
    update.localizedCallerName = "Kaede caller"
    update.hasVideo = true
    callProvider.reportNewIncomingCall(with: uuid, update: update) { error in
      completion()
      DispatchQueue.main.async {
        if let error {
          self.recordDebugEvent("voip_callkit_failed code=\((error as NSError).code)")
        } else {
          self.recordDebugEvent("voip_callkit_reported")
        }
        guard error == nil else {
          self.callIDs.removeValue(forKey: wake.deliveryID)
          self.releaseCall(uuid, callID: wake.deliveryID)
          return
        }
        self.redeemVoipWake(wake, state: state, uuid: uuid)
      }
    }
  }

  private func redeemVoipWake(_ wake: VoipWake, state: NativeRelayState, uuid: UUID) {
    guard let url = URL(string: "https://\(state.home)/api/v1/users/@me/push-devices/notifications/redeem-wake") else { return }
    var request = URLRequest(url: url)
    request.httpMethod = "POST"
    request.timeoutInterval = 8
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try? JSONSerialization.data(withJSONObject: [
      "installation_id": state.installationID,
      "version": 2,
      "route_id": wake.routeID,
      "event_token": wake.eventToken,
      "delivery_id": wake.deliveryID,
      "expires_at": wake.expiresAt,
      "wake_mac": wake.mac,
    ])
    URLSession.shared.dataTask(with: request) { [weak self] data, response, _ in
      DispatchQueue.main.async {
        guard let self, self.callIDs[wake.deliveryID] == uuid, self.nativeRelayState()?.voipRouteID == wake.routeID,
              let response = response as? HTTPURLResponse,
              response.statusCode == 200, let data,
              let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              result["kind"] as? String == "call",
              let callID = result["event_ref"] as? String,
              let channel = result["channel_ref"] as? String,
              let caller = result["title"] as? String else {
          self?.callIDs.removeValue(forKey: wake.deliveryID)
          self?.releaseCall(uuid, callID: wake.deliveryID)
          self?.recordDebugEvent("voip_redemption_failed status=\((response as? HTTPURLResponse)?.statusCode ?? 0)")
          self?.callProvider.reportCall(with: uuid, endedAt: Date(), reason: .failed)
          return
        }
        self.callIDs.removeValue(forKey: wake.deliveryID)
        if let previous = self.callIDs[callID], previous != uuid {
          if self.activeCalls.contains(previous) || self.pendingCallActions[uuid] == nil {
            self.callProvider.reportCall(with: uuid, endedAt: Date(), reason: .answeredElsewhere)
            self.releaseCall(uuid, callID: wake.deliveryID)
            return
          }
          self.callProvider.reportCall(with: previous, endedAt: Date(), reason: .answeredElsewhere)
          self.releaseCall(previous, callID: callID)
        }
        self.callIDs[callID] = uuid
        self.callDetails[callID] = (channel, caller)
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: caller)
        update.localizedCallerName = caller
        update.hasVideo = true
        self.callProvider.reportCall(with: uuid, updated: update)
        if let action = self.pendingCallActions.removeValue(forKey: uuid) {
          self.emitCallAction(action, callID: callID)
          if action != "answer" {
            self.callIDs.removeValue(forKey: callID)
            self.releaseCall(uuid, callID: callID)
          }
        }
      }
    }.resume()
  }

  private func emitCallAction(_ action: String, callID: String) {
    var arguments = ["callId": callID]
    if let details = callDetails[callID] {
      arguments["channelRef"] = details.channel
      arguments["callerName"] = details.caller
    }
    if let uuid = callIDs[callID] { arguments["accountKey"] = callAccounts[uuid] }
    queuedActions[callID] = (action, arguments)
    deliverCallAction(callID)
  }

  private func deliverCallAction(_ callID: String) {
    guard let account = callAccount, let event = queuedActions[callID], let channel = systemCallChannel,
          !delivering.contains(callID) else { return }
    if let owner = event.arguments["accountKey"], !owner.isEmpty, owner != account {
      queuedActions.removeValue(forKey: callID)
      endSystemCall(callID: callID) { _ in }
      return
    }
    delivering.insert(callID)
    channel.invokeMethod(event.action, arguments: event.arguments) { [weak self] reply in
      guard let self else { return }
      self.delivering.remove(callID)
      if reply as? Bool == false && event.action == "answer" {
        UIApplication.shared.requestSceneSessionActivation(nil, userActivity: nil, options: nil, errorHandler: nil)
      }
      if reply as? Bool == true {
        if self.queuedActions[callID]?.action == event.action { self.queuedActions.removeValue(forKey: callID) }
        else { self.deliverCallAction(callID) }
      }
    }
  }

  private func nativeRelayState() -> NativeRelayState? {
    guard !nativeRelayDisabled, let directory = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: Self.appGroup),
          let data = try? Data(contentsOf: directory.appendingPathComponent("push-state.json")) else { return nil }
    return try? JSONDecoder().decode(NativeRelayState.self, from: data)
  }

  private func authenticate(wake: VoipWake, secret: String) -> Bool {
    guard let key = Data(base64URLEncoded: secret),
          let supplied = Data(base64URLEncoded: wake.mac) else { return false }
    let canonical = Data("2\n\(wake.routeID)\n\(wake.eventToken)\n\(wake.deliveryID)\n\(wake.expiresAt)".utf8)
    let calculated = Data(HMAC<SHA256>.authenticationCode(for: canonical, using: SymmetricKey(data: key)))
    return calculated.count == supplied.count && zip(calculated, supplied).reduce(0) { $0 | ($1.0 ^ $1.1) } == 0
  }
}

extension AppDelegate: CXProviderDelegate {
  func providerDidReset(_ provider: CXProvider) {
    for (id, uuid) in Array(callIDs) {
      if callDetails[id] != nil { emitCallAction(activeCalls.contains(uuid) ? "ended" : "decline", callID: id) }
      releaseCall(uuid, callID: id)
    }
    callIDs.removeAll()
    callAudioActive = false
    externalAudio = false
    reportCallAudio()
  }

  func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
    guard let callID = callIDs.first(where: { $0.value == action.callUUID })?.key else {
      action.fail()
      return
    }
    externalAudio = true
    reportCallAudio()
    if activeCalls.contains(action.callUUID) {
      configureCallAudioSession()
      action.fulfill(withDateConnected: Date())
      return
    }
    answerActions[action.callUUID] = action
    if callDetails[callID] != nil { emitCallAction("answer", callID: callID) }
    else { pendingCallActions[action.callUUID] = "answer" }
    if callAccount == nil {
      UIApplication.shared.requestSceneSessionActivation(nil, userActivity: nil, options: nil, errorHandler: nil)
    }
  }

  func provider(_ provider: CXProvider, timedOutPerforming action: CXAction) {
    guard let answer = action as? CXAnswerCallAction,
          let callID = callIDs.first(where: { $0.value == answer.callUUID })?.key else { return }
    queuedActions.removeValue(forKey: callID)
    endSystemCall(callID: callID) { _ in }
  }

  func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
    guard let entry = callIDs.first(where: { $0.value == action.callUUID }) else { action.fulfill(); return }
    let kind = activeCalls.contains(action.callUUID) ? "ended" : "decline"
    if callDetails[entry.key] != nil {
      emitCallAction(kind, callID: entry.key)
      callIDs.removeValue(forKey: entry.key)
      releaseCall(action.callUUID, callID: entry.key)
    } else {
      pendingCallActions[action.callUUID] = kind
    }
    if callAccount == nil {
      UIApplication.shared.requestSceneSessionActivation(nil, userActivity: nil, options: nil, errorHandler: nil)
    }
    action.fulfill()
  }

  func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
    callAudioActive = true
    reportCallAudio()
  }
  func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
    callAudioActive = false
    if activeCalls.isEmpty && answerActions.isEmpty {
      externalAudio = false
    }
    reportCallAudio()
  }
}

extension AppDelegate: AVAudioPlayerDelegate {
  func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
    let complete = { [weak self] in
      guard let self, player === self.voiceCuePlayer else { return }
      self.finishVoiceCue()
    }
    if Thread.isMainThread { complete() } else { DispatchQueue.main.async(execute: complete) }
  }

  func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
    let complete = { [weak self] in
      guard let self, player === self.voiceCuePlayer else { return }
      self.finishVoiceCue()
    }
    if Thread.isMainThread { complete() } else { DispatchQueue.main.async(execute: complete) }
  }
}

private struct NativeRelayState: Decodable {
  let accountKey: String?
  let home: String
  let installationID: String
  let voipRouteID: String
  let voipWakeSecret: String

  enum CodingKeys: String, CodingKey {
    case home
    case accountKey = "account_key"
    case installationID = "installation_id"
    case voipRouteID = "voip_route_id"
    case voipWakeSecret = "voip_wake_secret"
  }
}

private struct VoipWake {
  let routeID: String
  let eventToken: String
  let deliveryID: String
  let expiresAt: Int
  let mac: String

  init?(_ value: [AnyHashable: Any]) {
    guard String(describing: value["sync_version"] ?? "") == "2",
          let routeID = value["route_id"] as? String,
          let eventToken = value["event_token"] as? String,
          let deliveryID = value["delivery_id"] as? String,
          let expiresAt = Int(String(describing: value["expires_at"] ?? "")),
          let mac = value["wake_mac"] as? String,
          expiresAt >= Int(Date().timeIntervalSince1970),
          expiresAt <= Int(Date().timeIntervalSince1970) + 600 else { return nil }
    self.routeID = routeID
    self.eventToken = eventToken
    self.deliveryID = deliveryID
    self.expiresAt = expiresAt
    self.mac = mac
  }
}

private extension Data {
  init?(base64URLEncoded value: String) {
    var encoded = value.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
    encoded.append(String(repeating: "=", count: (4 - encoded.count % 4) % 4))
    self.init(base64Encoded: encoded)
  }
}
