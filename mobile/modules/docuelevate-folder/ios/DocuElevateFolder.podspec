Pod::Spec.new do |s|
  s.name = 'DocuElevateFolder'
  s.version = '1.0.0'
  s.summary = 'DocuElevate folder source: remembers one picked folder and reads its documents'
  s.homepage = 'https://docuelevate.org'
  s.license = { :type => 'Apache-2.0' }
  s.author = 'DocuElevate'
  s.source = { :git => 'https://github.com/christianlouis/DocuElevate.git', :tag => s.version }
  s.platforms = { :ios => '16.4' }
  s.source_files = '**/*.{swift,h,m}'
  s.dependency 'ExpoModulesCore'
end
