import ImageIO
import XCTest
@testable import Runner

class RunnerTests: XCTestCase {
  @MainActor
  func testPastedHEICProducesAnOrientedStillWithMatchingFileType() throws {
    for (name, ext, type) in [
      ("rotated", "jpg", "public.jpeg"),
      ("translucent", "png", "public.png"),
    ] {
      let url = try XCTUnwrap(Bundle(for: Self.self).url(forResource: name, withExtension: "heic"))
      let path = try XCTUnwrap(AppDelegate.copyPastedImage(url))
      let output = URL(fileURLWithPath: path)
      defer { try? FileManager.default.removeItem(at: output) }

      XCTAssertEqual(output.pathExtension, ext)
      let source = try XCTUnwrap(CGImageSourceCreateWithURL(output as CFURL, nil))
      let actualType = try XCTUnwrap(CGImageSourceGetType(source))
      XCTAssertEqual(actualType as String, type)
      let image = try XCTUnwrap(CGImageSourceCreateImageAtIndex(source, 0, nil))
      if name == "rotated" {
        XCTAssertEqual(image.width, 120)
        XCTAssertEqual(image.height, 160)
      } else {
        XCTAssertNotEqual(image.alphaInfo, .none)
      }
    }
  }
}
