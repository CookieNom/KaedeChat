#import "KaedeVideoPip.h"
#import <AVKit/AVKit.h>
#import <ImageIO/ImageIO.h>
#import <stdatomic.h>
#import <WebRTC/RTCYUVHelper.h>
#import <WebRTC/RTCYUVPlanarBuffer.h>

// AVSampleBufferDisplayLayer continues presenting remote WebRTC frames while
// Flutter's texture rendering is suspended in the background.
@interface KaedePipVideoView : UIView <RTCVideoRenderer>
@end
@implementation KaedePipVideoView {
  atomic_bool _framePending;
}
+ (Class)layerClass { return AVSampleBufferDisplayLayer.class; }
- (void)setSize:(CGSize)size {}
- (void)renderFrame:(RTCVideoFrame*)frame {
  if (!frame || atomic_load(&_framePending)) return;
  id<RTCI420Buffer> source = [frame.buffer toI420];
  BOOL rotated = frame.rotation == RTCVideoRotation_90 || frame.rotation == RTCVideoRotation_270;
  id<RTCI420Buffer> pixels = [[RTCI420Buffer alloc]
      initWithWidth:rotated ? source.height : source.width
      height:rotated ? source.width : source.height];
  [RTCYUVHelper I420Rotate:source.dataY srcStrideY:source.strideY
      srcU:source.dataU srcStrideU:source.strideU srcV:source.dataV srcStrideV:source.strideV
      dstY:(uint8_t*)pixels.dataY dstStrideY:pixels.strideY
      dstU:(uint8_t*)pixels.dataU dstStrideU:pixels.strideU
      dstV:(uint8_t*)pixels.dataV dstStrideV:pixels.strideV
      width:source.width height:source.height mode:frame.rotation];
  CVPixelBufferRef buffer = NULL;
  if (CVPixelBufferCreate(kCFAllocatorDefault, pixels.width, pixels.height,
      kCVPixelFormatType_420YpCbCr8BiPlanarFullRange,
      (__bridge CFDictionaryRef)@{(id)kCVPixelBufferIOSurfacePropertiesKey: @{}}, &buffer) != kCVReturnSuccess) return;
  CVPixelBufferLockBaseAddress(buffer, 0);
  [RTCYUVHelper I420ToNV12:pixels.dataY srcStrideY:pixels.strideY
      srcU:pixels.dataU srcStrideU:pixels.strideU srcV:pixels.dataV srcStrideV:pixels.strideV
      dstY:CVPixelBufferGetBaseAddressOfPlane(buffer, 0)
      dstStrideY:(int)CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
      dstUV:CVPixelBufferGetBaseAddressOfPlane(buffer, 1)
      dstStrideUV:(int)CVPixelBufferGetBytesPerRowOfPlane(buffer, 1)
      width:pixels.width height:pixels.height];
  CVPixelBufferUnlockBaseAddress(buffer, 0);
  CMVideoFormatDescriptionRef format = NULL;
  CMSampleBufferRef sample = NULL;
  CMSampleTimingInfo timing = { kCMTimeInvalid, CMTimeMakeWithSeconds(CACurrentMediaTime(), 1000000000), kCMTimeInvalid };
  OSStatus status = CMVideoFormatDescriptionCreateForImageBuffer(kCFAllocatorDefault, buffer, &format);
  if (status == noErr) status = CMSampleBufferCreateReadyWithImageBuffer(kCFAllocatorDefault, buffer, format, &timing, &sample);
  if (format) CFRelease(format);
  CVPixelBufferRelease(buffer);
  if (status != noErr || !sample) return;
  CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sample, YES);
  CFDictionarySetValue((CFMutableDictionaryRef)CFArrayGetValueAtIndex(attachments, 0),
                      kCMSampleAttachmentKey_DisplayImmediately, kCFBooleanTrue);
  // Bound queued frames: do not retain an unbounded main-thread backlog.
  atomic_store(&_framePending, true);
  dispatch_async(dispatch_get_main_queue(), ^{
    AVSampleBufferDisplayLayer* layer = (AVSampleBufferDisplayLayer*)self.layer;
    layer.videoGravity = AVLayerVideoGravityResizeAspect;
    if (layer.status == AVQueuedSampleBufferRenderingStatusFailed) {
      self.hidden = YES;
      [layer flush];
    }
    if (layer.readyForMoreMediaData) {
      [layer enqueueSampleBuffer:sample];
      self.hidden = layer.status == AVQueuedSampleBufferRenderingStatusFailed;
    }
    CFRelease(sample);
    atomic_store(&self->_framePending, false);
  });
}
@end

// This stays underneath the video until the current track delivers a frame.
// It also works for voice-only calls, when Flutter has no texture to display.
@interface KaedePipAvatarView : UIView
- (void)updateWithArguments:(NSDictionary*)args;
@end

@implementation KaedePipAvatarView {
  UIImageView* _portrait;
  UILabel* _initial;
}

- (instancetype)initWithFrame:(CGRect)frame {
  self = [super initWithFrame:frame];
  if (!self) return nil;
  self.backgroundColor = [UIColor colorWithWhite:0.11 alpha:1];
  _portrait = [UIImageView new];
  _portrait.contentMode = UIViewContentModeScaleAspectFill;
  _portrait.backgroundColor = [UIColor colorWithWhite:0.24 alpha:1];
  _portrait.clipsToBounds = YES;
  [self addSubview:_portrait];
  _initial = [UILabel new];
  _initial.textAlignment = NSTextAlignmentCenter;
  _initial.textColor = UIColor.whiteColor;
  _initial.adjustsFontSizeToFitWidth = YES;
  [_portrait addSubview:_initial];
  return self;
}

- (void)layoutSubviews {
  [super layoutSubviews];
  CGFloat side = MIN(self.bounds.size.width, self.bounds.size.height) * 0.58;
  _portrait.bounds = CGRectMake(0, 0, side, side);
  _portrait.center = CGPointMake(CGRectGetMidX(self.bounds), CGRectGetMidY(self.bounds));
  _portrait.layer.cornerRadius = side / 2;
  _portrait.layer.borderWidth = side * 0.05;
  _initial.frame = CGRectInset(_portrait.bounds, side * 0.1, side * 0.1);
  _initial.font = [UIFont systemFontOfSize:side * 0.4 weight:UIFontWeightBold];
}

- (void)updateWithArguments:(NSDictionary*)args {
  _initial.text = [args[@"initial"] isKindOfClass:NSString.class] ? args[@"initial"] : @"?";
  _portrait.layer.borderColor = [args[@"speaking"] boolValue]
      ? [UIColor colorWithRed:35 / 255.0 green:165 / 255.0 blue:90 / 255.0 alpha:1].CGColor
      : UIColor.clearColor.CGColor;
  // An omitted image keeps the current photo on speaking changes. An explicit
  // null clears it immediately when switching participants.
  id avatar = args[@"avatar"];
  if (!avatar) return;
  _portrait.image = nil;
  if ([avatar isKindOfClass:FlutterStandardTypedData.class]) {
    NSData* data = ((FlutterStandardTypedData*)avatar).data;
    CGImageSourceRef source = CGImageSourceCreateWithData((__bridge CFDataRef)data, NULL);
    if (source) {
      NSDictionary* options = @{
        (__bridge NSString*)kCGImageSourceCreateThumbnailFromImageAlways: @YES,
        (__bridge NSString*)kCGImageSourceCreateThumbnailWithTransform: @YES,
        (__bridge NSString*)kCGImageSourceThumbnailMaxPixelSize: @128,
      };
      CGImageRef image = CGImageSourceCreateThumbnailAtIndex(source, 0, (__bridge CFDictionaryRef)options);
      if (image) {
        _portrait.image = [UIImage imageWithCGImage:image];
        CGImageRelease(image);
      }
      CFRelease(source);
    }
  }
  _initial.hidden = _portrait.image != nil;
}
@end

@interface KaedeVideoPip () <AVPictureInPictureControllerDelegate>
@property(nonatomic, strong) FlutterMethodChannel* channel;
@property(nonatomic, copy) RTCVideoTrack* (^resolver)(NSString*);
@property(nonatomic, strong) RTCVideoTrack* track;
@property(nonatomic, strong) KaedePipVideoView* video;
@property(nonatomic, strong) KaedePipAvatarView* avatar;
@property(nonatomic, strong) AVPictureInPictureController* controller;
@end

@implementation KaedeVideoPip
- (instancetype)initWithMessenger:(NSObject<FlutterBinaryMessenger>*)messenger
                   trackResolver:(RTCVideoTrack* (^)(NSString*))resolver {
  self = [super init];
  if (!self) return nil;
  self.resolver = resolver;
  self.channel = [FlutterMethodChannel methodChannelWithName:@"chat.kaede.mobile/video_pip" binaryMessenger:messenger];
  __weak KaedeVideoPip* weakSelf = self;
  [self.channel setMethodCallHandler:^(FlutterMethodCall* call, FlutterResult result) {
    KaedeVideoPip* owner = weakSelf;
    if (![call.method isEqualToString:@"configure"]) { result(FlutterMethodNotImplemented); return; }
    if (@available(iOS 15.0, *)) {
      NSDictionary* args = call.arguments;
      if (![args[@"enabled"] boolValue]) {
        [owner stop];
        result(@YES);
        return;
      }
      if (![AVPictureInPictureController isPictureInPictureSupported]) { result(@NO); return; }
      if (![owner configure:args]) {
        // Let the next room update or foreground transition retry setup.
        result([FlutterError errorWithCode:@"PIP_NOT_READY" message:nil details:nil]);
        return;
      }
      result(@YES);
    } else { result(@NO); }
  }];
  return self;
}

- (void)detachVideo {
  if (!self.video) return;
  [self.track removeRenderer:self.video];
  [self.video removeFromSuperview];
  [(AVSampleBufferDisplayLayer*)self.video.layer flushAndRemoveImage];
  self.track = nil;
  self.video = nil;
}

- (void)stop API_AVAILABLE(ios(15.0)) {
  [self detachVideo];
  [self.avatar removeFromSuperview];
  self.avatar = nil;
  AVPictureInPictureController* controller = self.controller;
  if (!controller) return;
  self.controller = nil;
  controller.delegate = nil;
  controller.canStartPictureInPictureAutomaticallyFromInline = NO;
  [controller stopPictureInPicture];
  // A full-screen source can still trigger automatic PiP after hangup.
  controller.contentSource = nil;
  [self.channel invokeMethod:@"state" arguments:@NO];
}

- (BOOL)configure:(NSDictionary*)args API_AVAILABLE(ios(15.0)) {
  if (!self.controller) {
    UIWindow* window = nil;
    for (UIScene* scene in UIApplication.sharedApplication.connectedScenes) {
      if ([scene isKindOfClass:UIWindowScene.class] &&
          (scene.activationState == UISceneActivationStateForegroundActive ||
           scene.activationState == UISceneActivationStateForegroundInactive)) {
        for (UIWindow* candidate in ((UIWindowScene*)scene).windows) {
          if (candidate.isKeyWindow) window = candidate;
        }
      }
    }
    UIView* source = window.rootViewController.view;
    if (!source) return NO;
    AVPictureInPictureVideoCallViewController* content = [AVPictureInPictureVideoCallViewController new];
    content.preferredContentSize = CGSizeMake(640, 360);
    self.avatar = [[KaedePipAvatarView alloc] initWithFrame:content.view.bounds];
    self.avatar.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight;
    [content.view addSubview:self.avatar];
    AVPictureInPictureControllerContentSource* contentSource =
        [[AVPictureInPictureControllerContentSource alloc] initWithActiveVideoCallSourceView:source contentViewController:content];
    self.controller = [[AVPictureInPictureController alloc] initWithContentSource:contentSource];
    if (!self.controller) return NO;
    self.controller.delegate = self;
    self.controller.canStartPictureInPictureAutomaticallyFromInline = YES;
  }
  [self.avatar updateWithArguments:args];
  NSString* trackId = [args[@"trackId"] isKindOfClass:NSString.class] ? args[@"trackId"] : nil;
  RTCVideoTrack* track = trackId ? self.resolver(trackId) : nil;
  if (self.track != track) {
    [self detachVideo];
    if (track) {
      // A new view prevents queued frames from the old track covering the avatar.
      self.track = track;
      self.video = [[KaedePipVideoView alloc] initWithFrame:self.avatar.frame];
      self.video.autoresizingMask = self.avatar.autoresizingMask;
      self.video.backgroundColor = UIColor.blackColor;
      self.video.hidden = YES;
      [self.avatar.superview addSubview:self.video];
      [track addRenderer:self.video];
    }
  }
  return !trackId || track != nil;
}

- (void)pictureInPictureControllerWillStartPictureInPicture:(AVPictureInPictureController*)controller {
  if (controller == self.controller) [self.channel invokeMethod:@"state" arguments:@YES];
}
- (void)pictureInPictureControllerDidStopPictureInPicture:(AVPictureInPictureController*)controller {
  if (controller == self.controller) [self.channel invokeMethod:@"state" arguments:@NO];
}
- (void)pictureInPictureController:(AVPictureInPictureController*)controller failedToStartPictureInPictureWithError:(NSError*)error {
  if (controller == self.controller) [self.channel invokeMethod:@"state" arguments:@NO];
}
- (void)pictureInPictureController:(AVPictureInPictureController*)controller restoreUserInterfaceForPictureInPictureStopWithCompletionHandler:(void (^)(BOOL))completionHandler {
  completionHandler(YES);
}
- (void)dispose {
  [self.channel setMethodCallHandler:nil];
  if (@available(iOS 15.0, *)) [self stop];
}
@end
