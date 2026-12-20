# Prepare a disposable CocoaPods source containing the public specs needed for iOS.
require 'cocoapods-core'
require 'digest'

url = 'https://github.com/CocoaPods/Specs.git'
lock = Pod::Lockfile.from_file(Pathname.new('mobile/ios/Podfile.lock'))
repos = lock.internal_data.fetch('SPEC REPOS')
abort 'Unexpected CocoaPods sources' unless repos.keys == [url]

repo = Pathname.new(ENV.fetch('CP_REPOS_DIR')).join('cocoapods')
repo.join('Specs').mkpath
system('git', 'init', '-q', repo.to_s, exception: true)
system('git', '-C', repo.to_s, 'config', 'remote.origin.url', url, exception: true)
# Match the public Specs repository's three-level directory layout.
repo.join('CocoaPods-version.yml').write("prefix_lengths: [1, 1, 1]\n")
source = Pod::Source.new(repo)
specs = repos.fetch(url).to_h { |name| [name, [lock.version(name).to_s, lock.checksum(name)]] }
# Shared Darwin plugins reference FlutterMacOS during resolution, but the
# iOS lockfile has no installed version or checksum for this macOS-only pod.
specs['FlutterMacOS'] ||= ['3.16.0', 'e3a770a0491c92e0a818040ef520b21a29defdbc']
specs.each do |name, (version, checksum)|
  abort 'Invalid pod path' unless [name, version].all? { |part| /\A[\w-][\w.+-]*\z/.match?(part) }
  file = source.pod_path(name).join(version, "#{name}.podspec.json")
  next if file.file? && Digest::SHA1.file(file).hexdigest == checksum

  file.dirname.mkpath
  remote = "https://raw.githubusercontent.com/CocoaPods/Specs/master/#{file.relative_path_from(repo)}"
  system('curl', '-fsS', '--retry', '2', '--max-time', '20', '-o', file.to_s, remote, exception: true)
  abort "Unexpected checksum for #{name} #{version}" unless Digest::SHA1.file(file).hexdigest == checksum
end
puts "Verified #{specs.size} public CocoaPods specs."
