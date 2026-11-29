# Exercise the post-install settings without installing pods or building iOS.
require 'ostruct'

def flutter_additional_ios_build_settings(_target); end

def post_install
  versions = [nil, '9.0', '12.0', '13.0', '15.0', '16.4']
  configs = versions.map do |version|
    settings = {'GCC_PREPROCESSOR_DEFINITIONS' => ['EXISTING=1']}
    settings['IPHONEOS_DEPLOYMENT_TARGET'] = version if version
    OpenStruct.new(build_settings: settings)
  end
  target = OpenStruct.new(build_configurations: configs)
  yield OpenStruct.new(pods_project: OpenStruct.new(targets: [target]))
  configs.zip(versions, ['15.0', '15.0', '15.0', '15.0', '15.0', '16.4']).each do |config, version, expected|
    raise "Incorrect deployment target for #{version.inspect}" unless
      config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'] == expected
    raise 'Lost permission definitions' unless
      config.build_settings['GCC_PREPROCESSOR_DEFINITIONS'] ==
        ['EXISTING=1', 'PERMISSION_MICROPHONE=1', 'PERMISSION_CAMERA=1']
  end
end

podfile = File.expand_path('../../mobile/ios/Podfile', __dir__)
hook = File.read(podfile).split(/^post_install /, 2).fetch(1)
eval("post_install #{hook}", binding, podfile)
puts 'Pod deployment targets and permission definitions verified.'
